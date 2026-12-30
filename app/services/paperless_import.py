"""Import an existing Paperless-ngx archive into DocuElevate (#1708).

The user picks one of their Paperless integrations (URL + API token, stored encrypted). A job walks
``/api/documents/`` page by page and remembers the next page, so a stopped run continues where it ended.

Modes:

* ``keep`` (default): take over Paperless' text and metadata (title, correspondent, document type, tags, created
  date). No OCR and no AI calls. The archived (searchable) PDF becomes the processed file when Paperless has one.
* ``pipeline``: hand the original file to the normal processing, as any upload.

A dry run only counts and lists the first documents. Every document is imported at most once per owner and
Paperless host (``PaperlessImportObject``), and a file whose content the owner already has is skipped.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import requests
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, PaperlessImportJob, PaperlessImportObject, UserIntegration
from app.utils import document_versions, get_unique_filepath_with_counter, hash_file, log_task_progress
from app.utils.encryption import decrypt_value
from app.utils.filename_utils import sanitize_filename
from app.utils.network import find_blocked_integration_host

logger = logging.getLogger(__name__)

PAGE_SIZE = 25
SAMPLE_SIZE = 20
MODES = ("keep", "pipeline")
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


class PaperlessImportError(RuntimeError):
    """A failure whose message is safe to show to the user."""


class PaperlessImportStopped(PaperlessImportError):
    """A failure that stops the whole job (the next documents would fail the same way)."""


def _check_quota(db: Session, owner_id: str) -> None:
    if not settings.multi_user_enabled:
        return
    from app.utils.subscription import QuotaExceeded, check_upload_allowed, get_user_tier_id

    try:
        check_upload_allowed(db, owner_id, get_user_tier_id(db, owner_id))
    except QuotaExceeded as exc:
        raise PaperlessImportStopped("Your plan's document limit is reached. Continue once it allows more.") from exc


@dataclass
class PaperlessClient:
    """Minimal read-only client for the Paperless-ngx REST API."""

    host: str
    token: str

    @classmethod
    def for_integration(cls, integration: UserIntegration) -> PaperlessClient:
        try:
            cfg = json.loads(integration.config or "{}")
        except ValueError:
            cfg = {}
        host = str(cfg.get("host") or cfg.get("url") or "").rstrip("/")
        if not host:
            raise PaperlessImportError("The Paperless connection has no address.")
        if urlsplit(host).scheme not in ("http", "https"):
            raise PaperlessImportError("The Paperless address must start with http:// or https://.")
        blocked = find_blocked_integration_host("PAPERLESS", cfg)
        if blocked:
            raise PaperlessImportError("The Paperless address points to a network DocuElevate may not reach.")
        try:
            creds = json.loads(decrypt_value(integration.credentials) or "{}") if integration.credentials else {}
        except ValueError:
            creds = {}
        token = str(creds.get("api_token") or "")
        if not token:
            raise PaperlessImportError("The Paperless connection has no API token.")
        return cls(host=host, token=token)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Token {self.token}", "Accept": "application/json"}

    def _get(self, path: str, **params: Any) -> requests.Response:
        try:
            response = requests.get(
                f"{self.host}{path}",
                headers=self.headers,
                params=params or None,
                timeout=settings.http_request_timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise PaperlessImportError("Paperless is not reachable.") from exc
        if response.status_code in (401, 403):
            raise PaperlessImportError("Paperless refused the API token.")
        if response.status_code != 200:
            raise PaperlessImportError(f"Paperless answered with status {response.status_code}.")
        return response

    def page(self, number: int) -> dict[str, Any]:
        data = self._get("/api/documents/", page=number, page_size=PAGE_SIZE, ordering="id").json()
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise PaperlessImportError("Paperless sent an unexpected answer.")
        return data

    def names(self, kind: str) -> dict[int, str]:
        """Map ids to names for correspondents, document_types or tags."""
        result: dict[int, str] = {}
        number = 1
        while number <= 200:
            data = self._get(f"/api/{kind}/", page=number, page_size=100).json()
            for item in data.get("results") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), int):
                    result[item["id"]] = str(item.get("name") or "")
            if not data.get("next"):
                break
            number += 1
        return result

    def download(self, doc_id: int, *, original: bool, dest_dir: str) -> str | None:
        """Download a document to *dest_dir*; ``None`` when Paperless has no such version."""
        params = {"original": "true"} if original else None
        try:
            with requests.get(
                f"{self.host}/api/documents/{int(doc_id)}/download/",
                headers={"Authorization": f"Token {self.token}"},
                params=params,
                timeout=settings.http_request_timeout,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code == 404:
                    return None
                if response.status_code != 200:
                    raise PaperlessImportError(f"Download failed with status {response.status_code}.")
                fd, path = tempfile.mkstemp(dir=dest_dir, prefix="paperless_")
                written = 0
                with os.fdopen(fd, "wb") as fh:
                    for chunk in response.iter_content(1024 * 1024):
                        written += len(chunk)
                        if written > _MAX_DOWNLOAD_BYTES:
                            fh.close()
                            os.remove(path)
                            raise PaperlessImportError("A document is too large to import.")
                        fh.write(chunk)
                return path
        except requests.RequestException as exc:
            raise PaperlessImportError("Paperless is not reachable.") from exc


@dataclass
class _Lookups:
    correspondents: dict[int, str]
    document_types: dict[int, str]
    tags: dict[int, str]


def map_metadata(doc: dict[str, Any], lookups: _Lookups) -> dict[str, Any]:
    """Translate a Paperless document into DocuElevate's metadata fields."""
    title = str(doc.get("title") or "").strip()
    created = str(doc.get("created_date") or doc.get("created") or "")[:10]
    correspondent = lookups.correspondents.get(doc.get("correspondent") or -1, "")
    doc_type = lookups.document_types.get(doc.get("document_type") or -1, "")
    tags = [lookups.tags[t] for t in doc.get("tags") or [] if isinstance(t, int) and t in lookups.tags]
    stem = sanitize_filename(title.replace(" ", "_")) or f"paperless_{doc.get('id')}"
    filename = f"{created}_{stem}" if len(created) == 10 else stem
    metadata: dict[str, Any] = {
        "title": title,
        "filename": filename,
        "correspondent": correspondent or "Unknown",
        "absender": correspondent or "Unknown",
        "document_type": doc_type or "Unknown",
        "tags": tags,
        "source": "paperless-ngx",
        "paperless_id": doc.get("id"),
    }
    if len(created) == 10:
        metadata["date"] = created
        metadata["document_date"] = created
    return metadata


def preview(doc: dict[str, Any], lookups: _Lookups) -> dict[str, Any]:
    """The short entry shown in a dry run."""
    meta = map_metadata(doc, lookups)
    return {
        "paperless_id": doc.get("id"),
        "title": meta["title"],
        "correspondent": meta["correspondent"],
        "document_type": meta["document_type"],
        "tags": meta["tags"],
        "date": meta.get("date"),
    }


def _already_imported(db: Session, owner_id: str, host: str, doc_id: int) -> bool:
    return (
        db.query(PaperlessImportObject.id)
        .filter_by(owner_id=owner_id, paperless_host=host, paperless_id=int(doc_id))
        .first()
        is not None
    )


def _owner_has_content(db: Session, owner_id: str, filehash: str) -> FileRecord | None:
    return db.query(FileRecord).filter(FileRecord.owner_id == owner_id, FileRecord.filehash == filehash).first()


def _store_keep(
    db: Session, job: PaperlessImportJob, doc: dict[str, Any], original: str, archive: str | None, lookups: _Lookups
) -> FileRecord:
    """Create a finished document from Paperless' own text and metadata, without OCR or AI."""
    from app.utils.tribe_inbox import document_scope

    name = sanitize_filename(str(doc.get("original_file_name") or "")) or f"paperless_{doc.get('id')}.pdf"
    ext = os.path.splitext(name)[1].lower() or ".pdf"
    base = str(uuid.uuid4())
    original_dir = os.path.join(settings.workdir, "original")
    processed_dir = os.path.join(settings.workdir, "processed")
    os.makedirs(original_dir, exist_ok=True)
    os.makedirs(processed_dir, exist_ok=True)
    original_path = get_unique_filepath_with_counter(original_dir, base, ext)
    shutil.move(original, original_path)
    processed_path = original_path
    if archive:
        processed_path = get_unique_filepath_with_counter(processed_dir, base, ".pdf")
        shutil.move(archive, processed_path)

    metadata = map_metadata(doc, lookups)
    text = str(doc.get("content") or "")
    record = FileRecord(
        owner_id=job.owner_id,
        filehash=hash_file(original_path),
        original_filename=name,
        local_filename=original_path,
        original_file_path=original_path,
        processed_file_path=processed_path,
        file_size=os.path.getsize(original_path),
        mime_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
        is_duplicate=False,
        ocr_text=text,
        ai_metadata=json.dumps(metadata, ensure_ascii=False),
        document_title=metadata["title"] or None,
        **document_scope(db, job.owner_id, None),
    )
    db.add(record)
    db.flush()
    document_versions.keep_received(db, record)
    if processed_path != original_path:
        document_versions.add(db, record, processed_path, [{"step": "import", "by": document_versions.MACHINE}])
    db.commit()
    db.refresh(record)
    task_id = f"paperless-import-{job.id}"
    log_task_progress(task_id, "create_file_record", "success", "Imported from Paperless-ngx", file_id=record.id)
    log_task_progress(task_id, "extract_text", "success", "Text taken over from Paperless-ngx", file_id=record.id)
    log_task_progress(
        task_id, "extract_metadata_with_gpt", "success", "Metadata taken over from Paperless-ngx", file_id=record.id
    )
    log_task_progress(task_id, "finalize_document_storage", "success", "Stored", file_id=record.id)
    try:
        from app.utils.meilisearch_client import index_document

        index_document(record, text, metadata)
    except Exception as exc:  # noqa: BLE001 - search is best effort and can be rebuilt
        logger.warning("Search indexing of an imported Paperless document failed: %s", type(exc).__name__)
    return record


def _store_pipeline(job: PaperlessImportJob, doc: dict[str, Any], original: str) -> None:
    from app.tasks.process_document import process_document

    name = sanitize_filename(str(doc.get("original_file_name") or "")) or f"paperless_{doc.get('id')}.pdf"
    dest = os.path.join(settings.workdir, f"paperless_{uuid.uuid4().hex}_{name}")
    shutil.move(original, dest)
    process_document.delay(dest, original_filename=name, owner_id=job.owner_id)


def import_document(
    db: Session, job: PaperlessImportJob, client: PaperlessClient, doc: dict[str, Any], lookups: _Lookups
) -> str:
    """Import one document. Returns ``imported`` or ``skipped``; raises on failure."""
    doc_id = doc.get("id")
    if not isinstance(doc_id, int):
        raise PaperlessImportError("Paperless listed a document without id.")
    if _already_imported(db, job.owner_id, client.host, doc_id):
        return "skipped"
    _check_quota(db, job.owner_id)
    os.makedirs(settings.workdir, exist_ok=True)
    original = client.download(doc_id, original=True, dest_dir=settings.workdir)
    if original is None:
        raise PaperlessImportError("Paperless has no file for a document.")
    checksum = hash_file(original)
    existing = _owner_has_content(db, job.owner_id, checksum)
    archive: str | None = None
    try:
        if existing is not None:
            os.remove(original)
            file_id: int | None = existing.id
            outcome = "skipped"
        elif job.mode == "pipeline":
            _store_pipeline(job, doc, original)
            file_id = None
            outcome = "imported"
        else:
            if doc.get("archived_file_name"):
                archive = client.download(doc_id, original=False, dest_dir=settings.workdir)
            file_id = _store_keep(db, job, doc, original, archive, lookups).id
            outcome = "imported"
    except Exception:
        for path in (original, archive):
            if path and os.path.exists(path):
                os.remove(path)
        raise
    db.add(
        PaperlessImportObject(
            owner_id=job.owner_id, paperless_host=client.host, paperless_id=doc_id, checksum=checksum, file_id=file_id
        )
    )
    db.commit()
    return outcome


def _lookups(client: PaperlessClient) -> _Lookups:
    return _Lookups(client.names("correspondents"), client.names("document_types"), client.names("tags"))


def run_job(db: Session, job: PaperlessImportJob, *, max_pages: int = 4) -> bool:
    """Work on *job* for up to *max_pages* pages. Returns True when the job is finished."""
    integration = db.query(UserIntegration).filter_by(id=job.integration_id, owner_id=job.owner_id).first()
    if integration is None:
        job.state, job.error = "failed", "The Paperless connection no longer exists."
        db.commit()
        return True
    try:
        client = PaperlessClient.for_integration(integration)
        lookups = _lookups(client)
        job.state = "running"
        db.commit()
        for _ in range(max_pages):
            db.refresh(job)
            if job.state == "cancelled":
                return True
            data = client.page(job.next_page)
            job.total = int(data.get("count") or 0)
            results = [d for d in data["results"] if isinstance(d, dict)]
            if job.dry_run:
                job.sample = json.dumps([preview(d, lookups) for d in results[:SAMPLE_SIZE]], ensure_ascii=False)
                job.state = "done"
                db.commit()
                return True
            for doc in results:
                try:
                    outcome = import_document(db, job, client, doc, lookups)
                except PaperlessImportStopped:
                    raise
                except PaperlessImportError as exc:
                    db.rollback()
                    job.failed += 1
                    job.error = str(exc)
                    logger.warning("Paperless import: document failed: %s", exc)
                else:
                    if outcome == "imported":
                        job.imported += 1
                    else:
                        job.skipped += 1
                db.commit()
            if not data.get("next"):
                job.state = "done"
                job.updated_at = datetime.now(timezone.utc)
                db.commit()
                return True
            job.next_page += 1
            db.commit()
    except PaperlessImportError as exc:
        db.rollback()
        job.state, job.error = "failed", str(exc)
        db.commit()
        return True
    return False

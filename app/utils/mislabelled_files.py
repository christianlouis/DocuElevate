"""Server-side inventory of mislabelled PDFs and opt-in reprocessing (#1703)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.engine import Row
from sqlalchemy.orm import Query, Session

from app import database
from app.models import FileProcessingStep, FileRecord
from app.utils.pdf_security import mislabelled_pdf_kind
from app.utils.user_scope import has_file_role

KINDS = ("base64_pdf", "einvoice_xml", "other_xml", "html", "mime_wrapped", "zip", "missing_file")
_PAGE_SIZE = 200


def _candidates(db: Session, owner: str | None) -> Query:
    # A converted document can have a .pdf working copy even if it arrived as a different type.
    stored_name = func.coalesce(func.nullif(FileRecord.original_file_path, ""), FileRecord.local_filename)
    query = db.query(
        FileRecord.id,
        FileRecord.original_file_path,
        FileRecord.local_filename,
    ).filter(
        FileRecord.is_duplicate.is_(False),
        or_(
            FileRecord.mime_type == "application/pdf",
            stored_name.ilike("%.pdf"),
            FileRecord.original_filename.ilike("%.pdf"),
        ),
    )
    if owner is not None:
        # Also compare in Python for databases with case-insensitive string comparisons.
        query = query.add_columns(FileRecord.owner_id).filter(FileRecord.owner_id == owner)
    return query


def _sources(owner: str | None) -> Iterator[Row[Any]]:
    """Release each database connection before opening files or contacting the queue."""
    last_id = 0
    while True:
        with database.SessionLocal() as db:
            query = _candidates(db, owner).filter(FileRecord.id > last_id).order_by(FileRecord.id)
            rows = list(query.limit(_PAGE_SIZE).yield_per(50))
            if not rows:
                return
            last_id = rows[-1].id
        # This server inventory includes unclaimed files and missing memberships.
        # Only dispatch needs an active owner role, checked in _queue.
        for row in rows:
            if owner is None or row.owner_id == owner:
                yield row
        if len(rows) < _PAGE_SIZE:
            return


def _inspect(source: Row[Any]) -> tuple[str | None, str | None]:
    """Probe the same source the reprocessing task will receive, preferring the immutable copy."""
    for path in (source.original_file_path, source.local_filename):
        if not path:
            continue
        try:
            if Path(path).is_file():
                with open(path, "rb") as stream:
                    return mislabelled_pdf_kind(stream), path
        except (OSError, ValueError):
            return "missing_file", None
    return "missing_file", None


def _queue(source: Row[Any], path: str, owner: str) -> bool:
    """Recheck the owner, source and current processing state after the disk probe."""
    from app.tasks.process_document import process_document

    with database.SessionLocal() as db:
        busy = (
            db.query(FileProcessingStep.file_id)
            .filter(FileProcessingStep.file_id == source.id, FileProcessingStep.status == "in_progress")
            .exists()
        )
        current = (
            _candidates(db, owner)
            .add_columns(FileRecord.original_filename, FileRecord.tenant_id, FileRecord.tribe_id, FileRecord.is_private)
            .filter(FileRecord.id == source.id, ~busy)
            .one_or_none()
        )
        if (
            current is None
            or current.owner_id != owner
            or current.original_file_path != source.original_file_path
            or current.local_filename != source.local_filename
            or not has_file_role(current, owner, db, minimum_role="owner")
        ):
            return False
    process_document.delay(path, original_filename=current.original_filename, file_id=current.id, owner_id=owner)
    return True


def scan(owner: str | None = None, *, queue_limit: int = 0) -> tuple[dict[str, list[int]], list[int]]:
    """Return file IDs by kind and the IDs queued for the explicitly selected owner."""
    files: dict[str, list[int]] = {kind: [] for kind in KINDS}
    queued: list[int] = []
    for source in _sources(owner):
        kind, path = _inspect(source)
        if kind is None:
            continue
        files[kind].append(source.id)
        if (
            owner
            and path
            and kind in ("base64_pdf", "einvoice_xml")
            and len(queued) < queue_limit
            and _queue(source, path, owner)
        ):
            queued.append(source.id)
    return files, queued

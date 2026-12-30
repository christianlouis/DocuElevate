"""Put signed originals in the place of processed copies from the time when filing a PDF broke its signature.

The original never changes. The broken copy is kept next to the results of :mod:`app.utils.text_layer_backfill`, which
also replaces the delivered copies: in the same place, under the same name, and only where the destination still holds
exactly the file DocuElevate delivered.
"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app import database
from app.models import FileRecord
from app.utils import document_versions
from app.utils import text_layer_backfill as copies
from app.utils.file_operations import hash_file
from app.utils.signed_pdf import is_signed
from app.utils.user_scope import has_file_role

_PAGE_SIZE = 500


def _broken_copy(record: FileRecord) -> Path | None:
    """Return the processed copy when it is not the signed original of this document."""
    original, path = record.original_file_path, copies.processed_pdf(record)
    if path is None or not original or not is_signed(original):
        return None
    if path.stat().st_size == Path(original).stat().st_size and hash_file(str(path)) == hash_file(original):
        return None
    return path


def candidates(owner_id: str) -> Iterator[int]:
    """Yield the documents of *owner_id*, newest first, whose original is signed and whose processed copy differs."""
    before: int | None = None
    while True:
        with database.SessionLocal() as db:
            query = db.query(FileRecord).filter(
                FileRecord.owner_id == owner_id,
                FileRecord.deleted_at.is_(None),
                FileRecord.legal_hold.is_(False),
                FileRecord.processed_file_path.isnot(None),
            )
            if before is not None:
                query = query.filter(FileRecord.id < before)
            rows = query.order_by(FileRecord.id.desc()).limit(_PAGE_SIZE).all()
            db.expunge_all()
        if not rows:
            return
        before = int(rows[-1].id)
        with ThreadPoolExecutor(4) as pool:
            for record, path in zip(rows, pool.map(_broken_copy, rows), strict=True):
                if path is not None:
                    yield int(record.id)


def restore(file_id: int, owner_id: str) -> str:
    """Put the signed original in the place of the processed copy. Repeating it changes nothing more.

    Returns:
        ``restored``, or ``skipped`` when there is nothing to do or the document may not be changed.
    """
    with database.SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id, owner_id=owner_id).first()
        if (
            record is None
            or record.deleted_at is not None
            or record.legal_hold
            or not has_file_role(record, owner_id, db, minimum_role="owner")
        ):
            return "skipped"
        path = _broken_copy(record)
        original = record.original_file_path
        if path is None or not original:
            return "skipped"
        step = {"step": "signed_original", "by": document_versions.MACHINE}
        copies.put_processed(db, file_id, path, Path(original).read_bytes(), step)
        db.commit()
    return "restored"


def results(file_ids: list[int]) -> dict[int, dict[int, str | None]]:
    """Return per document what happened at each of its destinations; ``None`` means still waiting."""
    found = {}
    for file_id in file_ids:
        with database.SessionLocal() as db:
            ids = copies.delivered_to(db, file_id)
        found[file_id] = {one: copies.stored_result(file_id, one) for one in ids}
    return found

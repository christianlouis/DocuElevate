"""Trash for deleted documents (#1706).

Deleting a document moves it to the trash: the row stays, ``deleted_at`` is set, and the document leaves the text and
vector search.  An ORM listener in ``app.models`` hides trashed rows from every query, so lists, counts, deliveries and
workers no longer see them.  The owner can restore a document until ``TRASH_RETENTION_DAYS`` have passed; then the
daily purge removes it for good, the same way the old immediate delete did.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import INCLUDE_TRASHED, DocumentReference, EmergencyDocument, FileRecord, MatterDocument

logger = logging.getLogger(__name__)

#: Rows the purge removes per run, so one run cannot hold a long transaction.
PURGE_BATCH = 500


def with_trashed(query: Query) -> Query:
    """Let *query* see trashed documents too."""
    return query.execution_options(**{INCLUDE_TRASHED: True})


def trashed_only(query: Query) -> Query:
    """Only documents in the trash."""
    return with_trashed(query).filter(FileRecord.deleted_at.isnot(None))


def retention_days() -> int:
    """Days a document stays restorable (at least one)."""
    try:
        return max(1, int(settings.trash_retention_days))
    except (TypeError, ValueError):
        return 30


def purge_after(record: FileRecord) -> datetime | None:
    """When the purge will remove *record*."""
    if record.deleted_at is None:
        return None
    deleted = record.deleted_at if record.deleted_at.tzinfo else record.deleted_at.replace(tzinfo=timezone.utc)
    return deleted + timedelta(days=retention_days())


def _drop_from_search(records: list[FileRecord]) -> None:
    """Remove documents from Meilisearch and Qdrant (best effort; the trash flag already hides them)."""
    from app.utils.meilisearch_client import delete_document

    for record in records:
        try:
            delete_document(record.id)
        except Exception as exc:  # noqa: BLE001 - search clean-up must not block the delete
            logger.warning("Could not remove trashed file %s from text search: %s", record.id, type(exc).__name__)
    if not settings.vector_index_enabled:
        return
    by_owner: dict[str | None, list[int]] = defaultdict(list)
    for record in records:
        by_owner[record.owner_id].append(int(record.id))
    try:
        from app.utils.vector_index import QdrantVectorIndex

        index = QdrantVectorIndex()
        for owner_id, ids in by_owner.items():
            index.delete_documents(ids, owner_id=owner_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not remove trashed files from vector search: %s", type(exc).__name__)


def _add_to_search(records: list[FileRecord]) -> None:
    """Put restored documents back into the search (best effort)."""
    from app.utils.page_completeness import _add_to_search as add_one

    for record in records:
        try:
            add_one(record)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not re-index restored file %s: %s", record.id, type(exc).__name__)


def move_to_trash(db: Session, records: list[FileRecord], deleted_by: str | None) -> list[int]:
    """Trash *records*; the caller has checked ownership and legal hold.  Commits."""
    now = datetime.now(timezone.utc)
    for record in records:
        record.deleted_at = now
        record.deleted_by = deleted_by
    db.commit()
    _drop_from_search(records)
    ids = [int(r.id) for r in records]
    logger.info("Moved %d file(s) to the trash: %s", len(ids), ids)
    return ids


def restore(db: Session, records: list[FileRecord]) -> list[int]:
    """Take *records* out of the trash.  Commits."""
    for record in records:
        record.deleted_at = None
        record.deleted_by = None
    db.commit()
    _add_to_search(records)
    ids = [int(r.id) for r in records]
    logger.info("Restored %d file(s) from the trash: %s", len(ids), ids)
    return ids


def delete_permanently(db: Session, records: list[FileRecord]) -> list[int]:
    """Remove trashed *records* for good, like the delete before the trash existed.  Commits."""
    if not records:
        return []
    from app.api.files import _delete_vector_chunks, _detach_processing_history
    from app.services.inbound_mail import drop_originals_of_files
    from app.tasks.agent_sidecar import property_memberships, queue_property_index
    from app.utils.pdf_delivery import discard_delivery_copies
    from app.utils.start_page import invalidate_attention_counts

    ids = [int(r.id) for r in records]
    _delete_vector_chunks(records)
    memberships = {r.id: (r.owner_id, property_memberships(db, r.id)) for r in records}
    _detach_processing_history(db, ids)
    mail_files = drop_originals_of_files(db, ids)
    # Not left to the foreign key: SQLite does not enforce it and gives ids out again, and a new document must never
    # take the place of a deleted one in the emergency folder.
    for table in (EmergencyDocument, MatterDocument, DocumentReference):
        db.query(table).filter(table.file_id.in_(ids)).delete(synchronize_session=False)
    for record in records:
        db.delete(record)
    db.commit()
    for path in mail_files:
        path.unlink(missing_ok=True)
    for file_id, (owner_id, years) in memberships.items():
        discard_delivery_copies(file_id)
        queue_property_index(owner_id, years)
        invalidate_attention_counts(owner_id)
    logger.info("Deleted %d file(s) permanently: %s", len(ids), ids)
    return ids


def purge_expired(db: Session, now: datetime | None = None) -> int:
    """Delete documents whose retention is over; returns how many were removed."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days())
    removed = 0
    while True:
        batch = (
            trashed_only(db.query(FileRecord))
            .filter(FileRecord.deleted_at < cutoff, FileRecord.legal_hold.isnot(True))
            .order_by(FileRecord.id)
            .limit(PURGE_BATCH)
            .all()
        )
        if not batch:
            return removed
        removed += len(delete_permanently(db, batch))

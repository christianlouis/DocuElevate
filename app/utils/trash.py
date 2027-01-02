"""Trash for deleted documents (#1706).

Deleting a document moves it to the trash: the row stays, ``deleted_at`` is set, and the document leaves the text and
vector search.  An ORM listener in ``app.models`` hides trashed rows from every query, so lists, counts, deliveries and
workers no longer see them.  The owner can restore a document until ``TRASH_RETENTION_DAYS`` have passed; then the
daily purge removes it for good, together with its files on disk (#1972).  The received file of a split stack stays
while letters made from it exist (#2083, ``app.utils.kept_originals``).
"""

from __future__ import annotations

import logging
import shutil
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import Column, delete, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import (
    INCLUDE_TRASHED,
    ArrivalStamp,
    DocumentReference,
    DocumentSource,
    DocumentVersion,
    EmergencyDocument,
    FileRecord,
    MatterDocument,
    MetadataCorrection,
    PaperOriginal,
    TrashedCopy,
    VersionStamp,
)
from app.utils import document_versions

logger = logging.getLogger(__name__)

#: Rows the purge removes per run, so one run cannot hold a long transaction.
PURGE_BATCH = 500

#: Columns of a document that name a file of its own in the working folder.
FILE_COLUMNS = (
    FileRecord.local_filename,
    FileRecord.original_file_path,
    FileRecord.sent_file_path,
    FileRecord.processed_file_path,
    FileRecord.original_pdfa_path,
    FileRecord.processed_pdfa_path,
    FileRecord.scan_archive_path,
)

#: Records per query that looks for other users of a file (keeps the number of SQL parameters low).
_SHARED_LOOKUP_BATCH = 50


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
    from app.services.duplicate_check import after_restore
    from app.utils import trashed_copies

    for record in records:
        record.deleted_at = None
        record.deleted_by = None
    coming_back = trashed_copies.request_return(db, [int(r.id) for r in records])
    db.commit()
    trashed_copies.queue(coming_back)
    _add_to_search(records)
    ids = [int(r.id) for r in records]
    after_restore(db, ids)
    logger.info("Restored %d file(s) from the trash: %s", len(ids), ids)
    return ids


def _own_files(record: FileRecord, root: Path, versions: Iterable[str] = ()) -> dict[Path, set[str]]:
    """Files of *record* and its *versions* inside *root*, each with every spelling the database may hold (#1972)."""
    names = [value for column in FILE_COLUMNS if (value := getattr(record, column.key))]
    if record.processed_file_path:
        names.append(str(Path(record.processed_file_path).with_suffix(".json")))  # the metadata next to the PDF
    if record.original_file_path:
        names.append(str(Path(record.original_file_path).with_suffix(".pdf")))  # what the converter wrote next to it
    names.extend(versions)
    files: dict[Path, set[str]] = {}
    for name in names:
        path = Path(name) if Path(name).is_absolute() else root / name
        resolved = path.resolve(strict=False)
        if root not in resolved.parents or path.is_symlink():
            logger.warning("File %s names a path outside the working folder or a link; it is left alone", record.id)
            continue
        files.setdefault(resolved, set()).update({name, str(path), str(resolved), str(resolved.relative_to(root))})
    return files


def _users_of(db: Session, files: list[dict[Path, set[str]]]) -> dict[Path, set[int]]:
    """Every document, trashed ones included, that names one of *files*."""
    users: dict[Path, set[int]] = defaultdict(set)
    for start in range(0, len(files), _SHARED_LOOKUP_BATCH):
        chunk = files[start : start + _SHARED_LOOKUP_BATCH]
        by_name = {name: path for own in chunk for path, names in own.items() for name in names}
        if not by_name:
            continue
        rows = with_trashed(db.query(FileRecord.id, *FILE_COLUMNS)).filter(
            or_(*(column.in_(by_name) for column in FILE_COLUMNS))
        )
        for file_id, *names in rows:
            for name in names:
                if name in by_name:
                    users[by_name[name]].add(int(file_id))
        for file_id, name in db.query(DocumentVersion.file_id, DocumentVersion.path).filter(
            DocumentVersion.path.in_(by_name)
        ):
            users[by_name[name]].add(int(file_id))
    return users


def _blocking_references() -> list[Column]:
    """Columns that name a document and have no rule of their own for its deletion.

    PostgreSQL refuses to delete the document while such a row exists.  Read from the models, so a new table is covered.
    """
    files = FileRecord.__table__
    return [
        column
        for table in FileRecord.metadata.sorted_tables
        for column in table.columns
        if any(key.references(files) and not key.ondelete for key in column.foreign_keys)
    ]


def _release_references(db: Session, file_id: int) -> None:
    """Remove what belongs to a document (review questions, shares, links, comments) and unlink the rest."""
    for column in _blocking_references():
        # On the tables, not the models: those would leave out twins that are in the trash themselves.
        if column.nullable:
            db.execute(update(column.table).where(column == file_id).values({column.name: None}))
        else:
            db.execute(delete(column.table).where(column == file_id))


def _remove_files(file_id: int, paths: dict[Path, set[str]], users: dict[Path, set[int]], keep: set[Path]) -> None:
    """Remove the files of a document that no other document uses, except *keep*."""
    for path in paths:
        if path not in keep and not users[path] - {file_id}:
            path.unlink(missing_ok=True)


def delete_permanently(db: Session, records: list[FileRecord], *, with_original: bool = False) -> list[int]:
    """Remove trashed *records* for good, together with their files in the working folder.  Commits.

    Each document goes on its own and is committed on its own: everything that belongs to it (history, original mail,
    references, files) goes with its row or stays with it.  A file that another document uses stays.  When a file or the
    row cannot be removed, that document stays in the trash and the others still go; the next purge tries again.

    A stack leaves its received file behind as proof while a letter made from it exists, and a mail stays while another
    document that came with it exists; *with_original* removes them too.  The last letter takes the kept file along.
    Returns the ids that are gone from the trash.
    """
    if not records:
        return []
    from app.api.files import _delete_vector_chunks, _detach_processing_history
    from app.services.inbound_mail import drop_originals_of_files
    from app.tasks.agent_sidecar import property_memberships, queue_property_index
    from app.utils.kept_originals import keep_only_original, letters_from, stored_original, without_letters
    from app.utils.pdf_delivery import discard_delivery_copies
    from app.utils.start_page import invalidate_attention_counts

    # Letters before the stack they were cut from: when all go together, no original has to stay.
    records = sorted(records, key=lambda r: r.split_parent_id is None)
    ids = [int(r.id) for r in records]
    parents = {int(r.split_parent_id) for r in records if r.split_parent_id}
    root = Path(settings.workdir).resolve()
    versions = document_versions.stored_paths(db, ids)
    own_files = {int(r.id): _own_files(r, root, versions.get(int(r.id), ())) for r in records}
    users = _users_of(db, list(own_files.values()))
    # Before the rows, so no text stays behind when the index is down.  Nothing is lost if a document then stays: it
    # left the index when it went to the trash, and restoring it adds it again.
    _delete_vector_chunks(records)
    memberships = {int(r.id): (r.owner_id, property_memberships(db, r.id)) for r in records}
    gone: list[int] = []
    for file_id, record in zip(ids, records, strict=True):
        needed = not with_original and bool(letters_from(db, [file_id]))
        proof = stored_original(record, root) if needed else None
        # Resolved, like the names in own_files. With the original stays the file it was made from.
        sent = document_versions.stored_file(record.sent_file_path)
        kept = {path.resolve() for path in (proof, sent) if path} if proof else set()
        try:
            with db.begin_nested():
                _detach_processing_history(db, [file_id])
                # A kept original stays linked to its mail.
                mail_files = [] if proof else drop_originals_of_files(db, [file_id], keep_for_others=not with_original)
                # EmergencyDocument is not left to the foreign key: SQLite does not enforce it and gives ids out again,
                # and a new document must never take the place of a deleted one in the emergency folder.
                for table in (
                    # The stamp and the checksums are what makes a kept original a proof.
                    *(() if proof else (ArrivalStamp, VersionStamp, DocumentVersion, DocumentSource)),
                    EmergencyDocument,
                    MatterDocument,
                    PaperOriginal,
                    DocumentReference,
                    MetadataCorrection,
                    TrashedCopy,
                ):
                    db.query(table).filter(table.file_id == file_id).delete(synchronize_session=False)
                if proof:
                    keep_only_original(db, record, proof)
                else:
                    document_versions.forget_sources(db, [file_id])
                    _release_references(db, file_id)
                    db.delete(record)
                db.flush()  # a refused delete must show before the files are gone
                _remove_files(file_id, own_files[file_id], users, kept)
        except OSError as exc:
            logger.warning("Could not remove the files of document %d, it stays: %s", file_id, type(exc).__name__)
            continue
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            logger.error("Could not delete document %d, it stays: %s still refers to it", file_id, constraint)
            continue
        # Per document: a later error must not bring back the rows of documents whose files are already gone.
        db.commit()
        gone.append(file_id)
        for path in own_files[file_id]:
            if path not in kept:
                users[path].discard(file_id)
        for path in mail_files:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove the original mail of document %d: %s", file_id, type(exc).__name__)
        owner_id, years = memberships[file_id]
        discard_delivery_copies(file_id)
        shutil.rmtree(root / "tmp" / "split-thumbs" / str(file_id), ignore_errors=True)
        shutil.rmtree(document_versions.folder_of(file_id), ignore_errors=True)
        queue_property_index(owner_id, years)
        invalidate_attention_counts(owner_id)
    logger.info("Deleted %d file(s) permanently: %s", len(gone), gone)
    if parents and gone:
        delete_permanently(db, without_letters(db, parents))
    return gone


def purge_expired(db: Session, now: datetime | None = None) -> int:
    """Delete documents whose retention is over; returns how many were removed."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days())
    from app.utils.kept_originals import without_letters
    from app.utils.trashed_copies import pending

    removed = 0
    last_id = 0
    while True:
        batch = (
            trashed_only(db.query(FileRecord))
            .filter(
                FileRecord.deleted_at < cutoff,
                FileRecord.kept_as_proof_at.is_(None),
                FileRecord.legal_hold.isnot(True),
                FileRecord.id > last_id,
            )
            .order_by(FileRecord.id)
            .limit(PURGE_BATCH)
            .all()
        )
        if not batch:
            # Letters can also go with an account; what was kept for them then has no use any more.
            return removed + len(delete_permanently(db, without_letters(db)))
        last_id = int(batch[-1].id)  # a document that could not be removed waits for the next run
        waiting = pending(db, [int(record.id) for record in batch])  # their copies are still being deleted
        removed += len(delete_permanently(db, [record for record in batch if record.id not in waiting]))

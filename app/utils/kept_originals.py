"""Keep the received file of a deleted stack while letters made from it exist (#2083).

A letter cut from a stack was never received as that file.  What arrived is the stack, so deleting the stack for good
would also take away the proof of its letters.  Such a stack keeps its row, stays hidden like every document in the
trash (``deleted_at``), and holds nothing but its original.  It goes for good with the last letter made from it, or as
soon as its owner says so.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, update
from sqlalchemy.orm import Session, aliased

from app.models import INCLUDE_TRASHED, FileRecord, InboundMail, InboundMailFile
from app.utils.document_versions import keep_only_received
from app.utils.version_stamp import forget_removed

#: What still belongs to a kept original: its time stamp and checksums, which pages became which letter,
#: and the mail it came with.
_STAYING_TABLES = frozenset(
    {
        "arrival_stamps",
        "document_sources",
        "document_split_proposals",
        "document_versions",
        "inbound_mail_files",
        "version_stamps",
    }
)

#: Everything DocuElevate read or made from the document.  Only the received file is kept.
_CLEARED = (
    "processed_file_path",
    "original_pdfa_path",
    "processed_pdfa_path",
    "scan_archive_path",
    "ocr_text",
    "ai_metadata",
    "document_title",
    "default_language_text",
    "translation_checkpoint",
    "embedding",
    "embedding_model",
    "page_completeness_detail",
)


def letters_from(db: Session, file_ids: Iterable[int]) -> dict[int, set[int]]:
    """Documents cut from each of *file_ids*; those in the trash count, because they can still come back."""
    found: dict[int, set[int]] = defaultdict(set)
    rows = db.query(FileRecord.split_parent_id, FileRecord.id).filter(FileRecord.split_parent_id.in_(set(file_ids)))
    for parent_id, file_id in rows.execution_options(**{INCLUDE_TRASHED: True}):
        found[int(parent_id)].add(int(file_id))
    return found


def documents_relying_on(db: Session, file_ids: Iterable[int]) -> dict[int, set[int]]:
    """Other documents whose proof is the original of one of *file_ids*: its letters, and what came in the same mail."""
    ids = set(file_ids)
    found = letters_from(db, ids)
    sibling = aliased(InboundMailFile)
    rows = (
        db.query(InboundMailFile.file_id, sibling.file_id)
        .join(sibling, sibling.mail_id == InboundMailFile.mail_id)
        .join(InboundMail, InboundMail.id == InboundMailFile.mail_id)
        .filter(
            InboundMailFile.file_id.in_(ids),
            sibling.file_id != InboundMailFile.file_id,
            InboundMail.raw_path.isnot(None),
        )
    )
    for file_id, other in rows:
        found[int(file_id)].add(int(other))
    return found


def stored_original(record: FileRecord, root: Path) -> Path | None:
    """The received file of *record* below *root*, or None when it is gone."""
    for name in (record.original_file_path, record.local_filename):
        if not name:
            continue
        path = Path(name) if Path(name).is_absolute() else root / name
        if not path.is_symlink() and root in path.resolve(strict=False).parents and path.is_file():
            return path
    return None


def keep_only_original(db: Session, record: FileRecord, original: Path) -> None:
    """Turn a trashed stack into a kept original.  The caller commits and removes the other files."""
    files = FileRecord.__table__
    for table in FileRecord.metadata.sorted_tables:
        if table.name in _STAYING_TABLES:
            continue
        for column in table.columns:
            rules = [key.ondelete for key in column.foreign_keys if key.references(files)]
            if not rules:
                continue
            # What the database does when the row goes.  On the tables, so twins in the trash are included.
            if rules[0] == "CASCADE" or not column.nullable:
                db.execute(delete(table).where(column == record.id))
            else:
                db.execute(update(table).where(column == record.id).values({column.name: None}))
    keep_only_received(db, int(record.id), original)
    forget_removed(db, int(record.id))
    for name in _CLEARED:
        setattr(record, name, None)
    if not record.original_file_path or not str(original).endswith(record.original_file_path):
        record.original_file_path = str(original)
    record.local_filename = record.original_file_path
    record.kept_as_proof_at = datetime.now(timezone.utc)


def without_letters(db: Session, file_ids: Iterable[int] | None = None) -> list[FileRecord]:
    """Kept originals that no document needs any more, among *file_ids* or all."""
    letter = aliased(FileRecord)
    counted = db.query(func.count(letter.id)).filter(letter.split_parent_id == FileRecord.id).scalar_subquery()
    query = db.query(FileRecord).filter(
        FileRecord.kept_as_proof_at.isnot(None), FileRecord.legal_hold.isnot(True), counted == 0
    )
    if file_ids is not None:
        query = query.filter(FileRecord.id.in_(set(file_ids)))
    return query.order_by(FileRecord.id).execution_options(**{INCLUDE_TRASHED: True}).all()

"""Recipients of a document besides its owner (#1487, #1144).

A recipient comes from a separator sheet printed for a person. Recording one
never changes the document's owner, Tribe or shares: it only adds the
recipient's own destinations to the delivery.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import DocumentRecipient, FileRecord, SeparatorSheet, TribeMembership

logger = logging.getLogger(__name__)

REASON_SEPARATOR_SHEET = "separator_sheet"


def _is_member(db: Session, tribe_id: str, user_id: str | None) -> bool:
    if not user_id:
        return False
    return (
        db.query(TribeMembership.id)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == user_id)
        .first()
        is not None
    )


def usable_sheet(db: Session, sheet_id: str | None, scan_owner_id: str | None) -> SeparatorSheet | None:
    """Return the sheet when it may route a document of *scan_owner_id*, else ``None``.

    Checked when the sheet is used, not only when it was printed: the scan's
    owner and the recipient must both still be members of the sheet's Tribe.
    A sheet that fails the check still separates documents; it just routes nothing.
    """
    if not sheet_id:
        return None
    sheet = db.get(SeparatorSheet, sheet_id)
    if sheet is None:
        return None
    if not _is_member(db, sheet.tribe_id, sheet.recipient_id) or not _is_member(db, sheet.tribe_id, scan_owner_id):
        logger.info("Separator sheet ignored for routing: recipient or scan owner is not in its Tribe")
        return None
    return sheet


def add_sheet_recipient(db: Session, file_id: int, sheet_id: str | None, scan_owner_id: str | None) -> str | None:
    """Record the recipient of *sheet_id* for *file_id*; return the recipient id or ``None``.

    Idempotent. The caller commits.
    """
    sheet = usable_sheet(db, sheet_id, scan_owner_id)
    if sheet is None:
        return None
    if sheet.first_used_file_id is None:
        sheet.first_used_file_id = file_id
        sheet.first_used_at = datetime.now(timezone.utc)
    exists = (
        db.query(DocumentRecipient.id)
        .filter(DocumentRecipient.file_id == file_id, DocumentRecipient.user_id == sheet.recipient_id)
        .first()
    )
    if exists is None:
        try:
            with db.begin_nested():
                db.add(
                    DocumentRecipient(
                        file_id=file_id,
                        user_id=sheet.recipient_id,
                        tribe_id=sheet.tribe_id,
                        reason=REASON_SEPARATOR_SHEET,
                        sheet_id=sheet.id,
                    )
                )
        except IntegrityError:
            pass  # recorded by a parallel run
    return str(sheet.recipient_id)


def delivery_recipients(db: Session, file_id: int | None) -> list[str]:
    """Return the recipients of *file_id* who get a delivery copy, owner excluded.

    Only recipients who are still members of the Tribe they were recorded for
    count. The owner's privacy wins: a private document goes only to recipients
    of sheets the owner printed themselves.
    """
    if not file_id:
        return []
    record = db.get(FileRecord, file_id)
    if record is None:
        return []
    rows = db.query(DocumentRecipient).filter(DocumentRecipient.file_id == file_id).all()
    recipients: list[str] = []
    for row in rows:
        if row.user_id == record.owner_id or not _is_member(db, row.tribe_id, row.user_id):
            continue
        if record.is_private:
            sheet = db.get(SeparatorSheet, row.sheet_id) if row.sheet_id else None
            if sheet is None or sheet.created_by != record.owner_id:
                continue
        recipients.append(str(row.user_id))
    return recipients


def is_delivery_recipient(db: Session, file_id: int, user_id: str) -> bool:
    """True when *user_id* is a current delivery recipient of *file_id*."""
    return user_id in delivery_recipients(db, file_id)

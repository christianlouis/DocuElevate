"""Recipients of a document besides its owner (#1487, #1144).

A recipient comes from a separator sheet printed for one or more people, or
for the whole Tribe. A normal document is then addressed to them: it lies with
them and is delivered to their own destinations, while its owner stays the
owner and can still open it (:func:`app.utils.pass_on.address_to`). A document of a Tribe source (the Tribe inbox)
is handed to the people on the sheet instead, see :mod:`app.utils.tribe_inbox`.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import DocumentRecipient, FileRecord, SeparatorSheet, Tribe, TribeMembership, TribeSettings
from app.utils.pass_on import REASON_ADDRESSEE, address_to
from app.utils.protection import LEVEL_E
from app.utils.user_scope import has_file_role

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


def sheet_people(db: Session, sheet: SeparatorSheet) -> list[str]:
    """Return the current members a sheet is for: its people, or the whole Tribe."""
    from app.utils.tribe_inbox import AUDIENCE_TRIBE, members

    current = members(db, sheet.tribe_id)
    if (sheet.audience or "person") == AUDIENCE_TRIBE:
        return current
    try:
        listed = json.loads(sheet.recipient_ids) if sheet.recipient_ids else []
    except ValueError:
        listed = []
    people = [str(p) for p in listed if isinstance(p, str)] or [str(sheet.recipient_id)]
    return [p for p in dict.fromkeys(people) if p in current]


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
    if not sheet_people(db, sheet) or not _is_member(db, sheet.tribe_id, scan_owner_id):
        logger.info("Separator sheet ignored for routing: recipients or scan owner are not in its Tribe")
        return None
    return sheet


def add_sheet_recipient(db: Session, file_id: int, sheet_id: str | None, scan_owner_id: str | None) -> str | None:
    """Route *file_id* to the people of *sheet_id*; return the first of them or ``None``.

    A document waiting in the inbox of the sheet's Tribe is handed to them (the
    first person owns it, or the whole Tribe sees it). Any other document keeps
    its owner and lies with the people on the sheet, like a letter the owner
    addressed on the split page. Nobody gets access to a private document, it
    only gains recipients of a copy. Idempotent. The caller commits.
    """
    from app.utils.tribe_inbox import AUDIENCE_TRIBE, add_recipient, assign

    sheet = usable_sheet(db, sheet_id, scan_owner_id)
    if sheet is None:
        return None
    record = db.get(FileRecord, file_id)
    if (
        record is None
        or record.owner_id != scan_owner_id
        or not has_file_role(record, scan_owner_id, db, minimum_role="owner")
        or record.tenant_id != sheet.tenant_id
        or (record.tribe_intake and record.tribe_id != sheet.tribe_id)
    ):
        return None
    tribe = db.get(Tribe, sheet.tribe_id)
    if tribe is None or tribe.tenant_id != record.tenant_id:
        return None
    if sheet.first_used_file_id is None:
        sheet.first_used_file_id = file_id
        sheet.first_used_at = datetime.now(timezone.utc)
    people = sheet_people(db, sheet)
    if record.assignment_pending and record.tribe_id == sheet.tribe_id:
        audience = AUDIENCE_TRIBE if sheet.audience == AUDIENCE_TRIBE else "person"
        assign(db, record, audience=audience, people=people, reason=REASON_SEPARATOR_SHEET, sheet_id=sheet.id)
        return people[0]
    if not record.is_private:
        address_to(db, record, people, sheet)
        return people[0]
    for person in people:
        if person != record.owner_id:
            add_recipient(db, file_id, person, sheet.tribe_id, REASON_SEPARATOR_SHEET, sheet.id)
    return people[0]


def delivery_recipients(db: Session, file_id: int | None) -> list[str]:
    """Return the recipients of *file_id* who get a delivery copy, owner excluded.

    Only recipients who are still members of the Tribe they were recorded for
    count. The owner's privacy wins: a private document goes only to recipients
    of sheets the owner printed themselves, unless it came in through the shared
    intake of that Tribe (then the sheet or a Tribe admin decided who gets it), or the
    owner confirmed the recipient in their carve-out or while splitting a scan.
    While a Tribe intake document waits in the inbox, the Tribe admins get it.
    """
    from app.utils.tribe_inbox import is_tribe_intake, pending_admins

    if not file_id:
        return []
    record = db.get(FileRecord, file_id)
    if record is None or record.protection_level == LEVEL_E:  # goes to nobody but the owner (#1577)
        return []
    rows = db.query(DocumentRecipient).filter(DocumentRecipient.file_id == file_id).all()
    recipients: list[str] = []
    for row in rows:
        if row.user_id == record.owner_id or not _is_member(db, row.tribe_id, row.user_id):
            continue
        # A carve-out copy (#1145) was confirmed by the owner, who runs the carve-out on their own documents.
        # The same goes for the person a letter is addressed to, which the owner confirmed on the split page. With a
        # separator sheet it depends on who printed the sheet, see below.
        if row.reason == "carveout" or (row.reason == REASON_ADDRESSEE and not row.sheet_id):
            recipients.append(str(row.user_id))
            continue
        if record.is_private and not (is_tribe_intake(record) and row.tribe_id == record.tribe_id):
            sheet = db.get(SeparatorSheet, row.sheet_id) if row.sheet_id else None
            if sheet is None or sheet.created_by != record.owner_id:
                continue
        recipients.append(str(row.user_id))
    for admin in pending_admins(db, record):
        if admin not in recipients:
            recipients.append(admin)
    return recipients


def owner_gets_copy(db: Session, file_id: int | None) -> bool:
    """Return ``False`` when *file_id* is only for other people and their Tribe files such letters with them alone.

    A letter that is also for its owner always goes to the owner's destinations. With several Tribes involved, one
    that wants the copy is enough. Whether the others can take the letter at all is up to the caller.
    """
    if not file_id:
        return True
    owner_id = db.query(FileRecord.owner_id).filter(FileRecord.id == file_id).scalar()
    current = set(delivery_recipients(db, file_id))
    rows = db.query(DocumentRecipient).filter_by(file_id=file_id, reason=REASON_ADDRESSEE).all()
    if any(row.user_id == owner_id for row in rows):
        return True
    tribes = {str(row.tribe_id) for row in rows if row.user_id in current}
    if not tribes:
        return True
    switched_off = db.query(TribeSettings.tribe_id).filter(
        TribeSettings.tribe_id.in_(tribes), TribeSettings.file_owner_copies.is_(False)
    )
    return switched_off.count() < len(tribes)


def is_delivery_recipient(db: Session, file_id: int, user_id: str) -> bool:
    """True when *user_id* is a current delivery recipient of *file_id*."""
    return user_id in delivery_recipients(db, file_id)

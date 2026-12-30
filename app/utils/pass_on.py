"""Give a letter to somebody else in a shared Tribe, and take it back (#1756).

Passing on gives access to the same letter (a ``FileShare`` as viewer) and puts it into that person's compartment. It
copies nothing. Putting a file into the person's own storage is a second, explicit step, because a delivered file
cannot be taken back.
"""

import os

from sqlalchemy.orm import Session

from app.models import FILE_SHARE_ROLE_VIEWER, DocumentRecipient, FileRecord, FileShare, SeparatorSheet, TribeMembership
from app.utils.protection import LEVEL_E
from app.utils.tribe_people import Person

REASON_PASSED_ON = "passed_on"
REASON_ADDRESSEE = "addressee"
"""A letter from the owner's own scan is addressed to this person, and lies with them instead of the owner.

The owner has such an entry too when the letter is for both, or when they said that it is theirs.
"""


def refusal(record: FileRecord) -> str:
    """Return why nobody else may get this letter: ``private``, ``locked``, ``waiting`` or nothing."""
    if record.protection_level == LEVEL_E:
        return "locked"
    if record.is_private:
        return "private"
    return "waiting" if record.assignment_pending else ""


def takers(db: Session, record: FileRecord, people: list[Person]) -> list[Person]:
    """Return who of *people* the letter can be passed on to.

    That is everyone in the user's Tribes besides the owner. Somebody known only through a Tribe of another tenant is
    left out, because access never crosses tenants.
    """
    others = [person for person in people if person.user_id and person.tribe_ids and person.user_id != record.owner_id]
    same_tenant = db.query(TribeMembership.user_id).filter(
        TribeMembership.tenant_id == record.tenant_id, TribeMembership.user_id.in_([one.user_id for one in others])
    )
    reachable = {str(user_id) for (user_id,) in same_tenant}
    return [person for person in others if person.user_id in reachable]


def holders(db: Session, file_id: int) -> set[str]:
    """Return the ids of everyone the letter was passed on to."""
    return {str(user_id) for (user_id,) in db.query(FileShare.shared_with_user_id).filter_by(file_id=file_id)}


def give(db: Session, record: FileRecord, giver_id: str, person_id: str) -> bool:
    """Give *person_id* access. Return ``False`` when they already have it. The caller checks both people and commits."""
    if person_id in holders(db, int(record.id)):
        return False
    db.add(FileShare(file_id=record.id, owner_id=giver_id, shared_with_user_id=person_id, role=FILE_SHARE_ROLE_VIEWER))
    return True


def take_back(db: Session, file_id: int, person_id: str) -> bool:
    """Remove the access and later deliveries. Files already in a storage stay. The caller commits."""
    db.query(DocumentRecipient).filter(
        DocumentRecipient.file_id == file_id,
        DocumentRecipient.user_id == person_id,
        DocumentRecipient.reason.in_((REASON_PASSED_ON, REASON_ADDRESSEE)),
    ).delete(synchronize_session=False)
    return bool(db.query(FileShare).filter_by(file_id=file_id, shared_with_user_id=person_id).delete())


def address_to(
    db: Session, record: FileRecord, person_ids: list[str], sheet: SeparatorSheet | None = None
) -> list[str]:
    """Record that *record* is addressed to *person_ids* and return those who newly get it.

    They can read it and it is delivered to their storage; the owner stays the owner. With the owner among *person_ids*
    the letter stays with them as well. Only people who share a Tribe of the letter's tenant with the owner count,
    checked now and not only when the owner chose them. *sheet* is the separator sheet that names them. Idempotent. The caller checked that the owner decided this,
    and commits.
    """
    from app.utils.tribe_people import tribe_people

    if not record.owner_id or record.protection_level == LEVEL_E or record.assignment_pending:
        return []
    if record.owner_id in person_ids:
        _keep_with_owner(db, record, sheet)
    reachable = {person.user_id: person for person in takers(db, record, tribe_people(db, str(record.owner_id)))}
    added = []
    for person_id in dict.fromkeys(person_ids):
        person = reachable.get(person_id)
        if person is None or db.query(DocumentRecipient.id).filter_by(file_id=record.id, user_id=person_id).first():
            continue
        db.add(
            DocumentRecipient(
                file_id=record.id,
                user_id=person_id,
                tribe_id=sheet.tribe_id if sheet else min(person.tribe_ids),
                reason=REASON_ADDRESSEE,
                sheet_id=sheet.id if sheet else None,
            )
        )
        give(db, record, str(record.owner_id), person_id)
        added.append(person_id)
    db.flush()
    return added


def _keep_with_owner(db: Session, record: FileRecord, sheet: SeparatorSheet | None = None) -> None:
    """Note that the letter is for its owner, so that nothing addresses it to somebody else on its own."""
    if db.query(DocumentRecipient.id).filter_by(file_id=record.id, user_id=record.owner_id).first():
        return
    db.add(
        DocumentRecipient(
            file_id=record.id,
            user_id=record.owner_id,
            tribe_id=str(record.tribe_id or ""),
            reason=REASON_ADDRESSEE,
            sheet_id=sheet.id if sheet else None,
        )
    )


def bring_back(db: Session, record: FileRecord) -> list[str]:
    """Take the letter back from everyone it is addressed to and return them. The caller checked the owner and commits."""
    others = [person_id for person_id in addressees(db, int(record.id)) if person_id != record.owner_id]
    for person_id in others:
        take_back(db, int(record.id), person_id)
    if others:
        _keep_with_owner(db, record)
    return others


def addressees(db: Session, file_id: int) -> list[str]:
    """Return the ids of the people the letter is addressed to, the owner only when it is said to be for them."""
    rows = db.query(DocumentRecipient.user_id).filter_by(file_id=file_id, reason=REASON_ADDRESSEE)
    return [str(user_id) for (user_id,) in rows.order_by(DocumentRecipient.id)]


def add_storage_copy(db: Session, file_id: int, person: Person, tribe_id: str | None) -> bool:
    """Record *person* for deliveries of the letter. Return ``False`` when they already get it. The caller commits."""
    if db.query(DocumentRecipient.id).filter_by(file_id=file_id, user_id=person.user_id).first():
        return False
    tribe = tribe_id if tribe_id in person.tribe_ids else min(person.tribe_ids)
    db.add(DocumentRecipient(file_id=file_id, user_id=person.user_id, tribe_id=tribe, reason=REASON_PASSED_ON))
    return True


def deliver_to(record: FileRecord, person_ids: list[str]) -> None:
    """Queue a copy of a finished letter for the storage of everyone in *person_ids* who has one."""
    from app.tasks.send_to_all import get_user_destination_count, send_to_user_destinations

    path = str(record.processed_file_path or "")
    if not os.path.isfile(path):
        return  # still being processed: the normal delivery takes the new people along
    for person_id in person_ids:
        if get_user_destination_count(person_id) > 0:
            send_to_user_destinations.delay(path, person_id, record.id, from_tribe=True)

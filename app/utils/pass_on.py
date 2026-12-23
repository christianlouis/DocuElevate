"""Give a letter to somebody else in a shared Tribe, and take it back (#1756).

Passing on gives access to the same letter (a ``FileShare`` as viewer) and puts it into that person's compartment. It
copies nothing. Putting a file into the person's own storage is a second, explicit step, because a delivered file
cannot be taken back.
"""

from sqlalchemy.orm import Session

from app.models import FILE_SHARE_ROLE_VIEWER, DocumentRecipient, FileRecord, FileShare, TribeMembership
from app.utils.protection import LEVEL_E
from app.utils.tribe_people import Person

REASON_PASSED_ON = "passed_on"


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
    db.query(DocumentRecipient).filter_by(file_id=file_id, user_id=person_id, reason=REASON_PASSED_ON).delete()
    return bool(db.query(FileShare).filter_by(file_id=file_id, shared_with_user_id=person_id).delete())


def add_storage_copy(db: Session, file_id: int, person: Person, tribe_id: str | None) -> bool:
    """Record *person* for deliveries of the letter. Return ``False`` when they already get it. The caller commits."""
    if db.query(DocumentRecipient.id).filter_by(file_id=file_id, user_id=person.user_id).first():
        return False
    tribe = tribe_id if tribe_id in person.tribe_ids else min(person.tribe_ids)
    db.add(DocumentRecipient(file_id=file_id, user_id=person.user_id, tribe_id=tribe, reason=REASON_PASSED_ON))
    return True

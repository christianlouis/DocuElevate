"""Pass a letter on inside the Tribe (#1756).

Unlike ``/files/{id}/shares``, which can name any user, these endpoints only accept members of the caller's own Tribes.
"""

import logging
import os
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.utils import pass_on
from app.utils.assignment_rules import brought_back
from app.utils.audit_service import record_event_from_request
from app.utils.tribe_people import Person, tribe_people
from app.utils.user_scope import get_current_owner_id, get_file_role

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/{file_id}/copies", tags=["sharing"])
letter_router = APIRouter(prefix="/files/{file_id}", tags=["files"])
"""Works without the ``sharing`` feature: it only ends access that addressing a letter gave."""
DbSession = Annotated[Session, Depends(get_db)]


def _own_letter(request: Request, db: Session, file_id: int) -> tuple[FileRecord, str]:
    """Return the letter and its owner's id, or raise 404 for a stranger and 403 for a reader."""
    owner_id = get_current_owner_id(request)
    record = db.get(FileRecord, file_id)
    role = get_file_role(record, owner_id, db) if record else None
    if record is None or role is None or owner_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can pass a letter on")
    return record, owner_id


def _taker(db: Session, record: FileRecord, owner_id: str, user_id: str) -> Person:
    """Return the person, or raise 404 when they are in none of the owner's Tribes. Refuse what must stay put."""
    person = next(
        (one for one in pass_on.takers(db, record, tribe_people(db, owner_id)) if one.user_id == user_id), None
    )
    if person is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This person is not in your Tribe")
    reason = pass_on.refusal(record)
    if reason:
        raise HTTPException(status.HTTP_409_CONFLICT, f"This letter cannot be passed on: {reason}")
    return person


def _audit(db: Session, request: Request, action: str, file_id: int, user_id: str) -> None:
    record_event_from_request(
        db, request, action=action, resource_type="file", resource_id=str(file_id), details={"person": user_id}
    )


@router.put("/{user_id}", summary="Pass a letter on to a member of your Tribe")
@require_login
def give_copy(request: Request, file_id: int, user_id: str, db: DbSession) -> dict[str, Any]:
    """Give a member of the caller's Tribes read access. Nothing is copied or delivered. Repeating it changes nothing."""
    record, owner_id = _own_letter(request, db, file_id)
    _taker(db, record, owner_id, user_id)
    if pass_on.give(db, record, owner_id, user_id):
        db.commit()
        _audit(db, request, "letter_passed_on", file_id, user_id)
    return {"file_id": file_id, "user_id": user_id, "has_copy": True}


@router.delete("/{user_id}", summary="Take a passed-on letter back")
@require_login
def take_copy_back(request: Request, file_id: int, user_id: str, db: DbSession) -> dict[str, Any]:
    """Remove the access. It also works for somebody who has left the Tribe. Files in their storage stay there."""
    _own_letter(request, db, file_id)
    taken = pass_on.take_back(db, file_id, user_id)
    db.commit()
    if taken:
        _audit(db, request, "letter_taken_back", file_id, user_id)
    return {"file_id": file_id, "user_id": user_id, "has_copy": False}


@router.post("/{user_id}/storage", status_code=status.HTTP_202_ACCEPTED, summary="Also file it in their storage")
@require_login
def file_copy(request: Request, file_id: int, user_id: str, db: DbSession) -> dict[str, Any]:
    """Deliver the letter to the storage of somebody it was passed on to. That file cannot be taken back.

    409 when the letter was not passed on to them, they have no storage, or there is no finished PDF yet.
    """
    from app.tasks.send_to_all import get_user_destination_count, send_to_user_destinations

    record, owner_id = _own_letter(request, db, file_id)
    person = _taker(db, record, owner_id, user_id)
    if user_id not in pass_on.holders(db, file_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Pass the letter on first")
    if get_user_destination_count(user_id) <= 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "This person has not connected a storage")
    path = str(record.processed_file_path or "")
    if not os.path.isfile(path):
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no finished PDF of this letter yet")
    if pass_on.add_storage_copy(db, file_id, person, record.tribe_id):
        db.commit()
        send_to_user_destinations.delay(path, user_id, file_id)
        _audit(db, request, "letter_filed_for_other", file_id, user_id)
    return {"file_id": file_id, "user_id": user_id, "filed": True}


@letter_router.post("/bring-back", summary="Take back a letter that is addressed to somebody else")
@require_login
def bring_back(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Let the letter lie with its owner again and end the access of everyone it was addressed to.

    It is not addressed to somebody on its own again. Files already in their storage stay there. Repeating it changes
    nothing.
    """
    record, owner_id = _own_letter(request, db, file_id)
    people = pass_on.bring_back(db, record)
    brought_back(db, owner_id, file_id, people)
    db.commit()
    for user_id in people:
        _audit(db, request, "letter_taken_back", file_id, user_id)
    return {"file_id": file_id, "taken_from": len(people)}

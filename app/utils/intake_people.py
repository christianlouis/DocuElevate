"""Whom a waiting document of a Tribe's shared intake is for, as far as AI is concerned (#1431).

The people a document is for decide whether it may go to AI, so they have to be known before the first AI
call. This check reads the text that was extracted locally and uses the Tribe's identity profiles and learned
numbers. It uses no AI itself. The result is stored on the document and read by :mod:`app.utils.ai_consent`;
it does not assign, share or deliver anything.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, IntakePerson, RecipientProfile, UserProfile
from app.utils.ai_consent import PEOPLE_CLEAR, PEOPLE_UNCLEAR, ai_enabled_for_file
from app.utils.learned_identifiers import WEAK_KINDS, match
from app.utils.recipient_classifier import Profile, classify, profile_from_row
from app.utils.tribe_inbox import members, pending_inbox_filter
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)

#: How many waiting documents a preview checks, newest first.
PREVIEW_LIMIT = 100


def member_profiles(
    db: Session, tribe_id: str, member_ids: list[str], rows: list[RecipientProfile] | None = None
) -> list[Profile]:
    """Return the Tribe's identity profiles, plus the account name of every member without one.

    *rows* replaces the stored profiles, to try a change before it is saved.
    """
    if rows is None:
        rows = db.query(RecipientProfile).filter(RecipientProfile.tribe_id == tribe_id).all()
    profiles = [profile_from_row(row) for row in rows]
    described = {profile.user_id for profile in profiles if profile.kind == "person"}
    names = db.query(UserProfile.user_id, UserProfile.display_name).filter(UserProfile.user_id.in_(member_ids))
    for user_id, name in names:
        # A first name alone says too little.
        if user_id not in described and name and len(name.split()) > 1:
            profiles.append(Profile(label=name, user_id=user_id, names=[name]))
    return profiles


def recognise(
    db: Session, tribe_id: str, text: str, rows: list[RecipientProfile] | None = None
) -> tuple[str, list[str]]:
    """Return the state (``clear`` or ``unclear``) and the members *text* is, or may be, for.

    *rows*: see :func:`member_profiles`.
    """
    current = members(db, tribe_id)
    result = classify(text, member_profiles(db, tribe_id, current, rows))
    certain: set[str] = set()
    possible: set[str] = set()
    for person, numbers in match(db, tribe_id, text).items():
        # An account only says who pays, not whom the letter is about.
        weak = all(number.kind in WEAK_KINDS for number in numbers)
        (possible if weak else certain).add(person)
    (certain if result.decision in ("auto", "shared") else possible).update(result.recipients)
    clear = bool(certain) and certain <= set(current)
    if result.several_certain and not set(result.recipients) <= certain:
        clear = False
    people = certain if clear else certain | possible
    return (PEOPLE_CLEAR if clear else PEOPLE_UNCLEAR), [person for person in current if person in people]


def _store(db: Session, record: FileRecord, state: str, people: list[str]) -> None:
    db.query(IntakePerson).filter(IntakePerson.file_id == record.id).delete(synchronize_session=False)
    db.add_all(IntakePerson(file_id=record.id, user_id=person) for person in people)
    record.intake_people_state = state


def check_people(db: Session, file_id: int | None, texts: list[str]) -> bool:
    """Store whom the waiting document *file_id* is for; return False when it is not a waiting one.

    A stack that is not split yet passes one text per page. It counts as unclear, and everybody a page may be
    for is kept, because pages that name nobody may belong to somebody else. The caller commits.
    """
    record = db.get(FileRecord, file_id) if file_id else None
    if record is None or not record.tribe_intake or not record.assignment_pending:
        return False
    tribe_id = str(record.tribe_id)
    results = [recognise(db, tribe_id, text) for text in texts if text.strip()]
    if len(texts) == 1 and results:
        state, people = results[0]
    else:
        state = PEOPLE_UNCLEAR
        people = list(dict.fromkeys(person for _state, found in results for person in found))
    _store(db, record, state, people)
    return True


def people_decide_ai(file_id: int | None, texts: list[str]) -> bool | None:
    """Check whom a waiting document is for, then decide whether it may go to AI.

    Returns ``None`` for every other document (the usual rules apply unchanged). When the check fails, the
    document keeps its earlier state, so nothing goes out that was not allowed before.
    """
    from app.database import SessionLocal

    if not file_id:
        return None
    try:
        with SessionLocal() as db:
            if not check_people(db, file_id, texts):
                return None
            db.commit()
    except Exception as exc:  # noqa: BLE001 - the stored state stands
        logger.warning("Could not check whom file_id=%s is for: %s", file_id, type(exc).__name__)
        return None
    return ai_enabled_for_file(file_id)


def preview_change(
    db: Session, tribe_id: str, actor: str, *, replaced_id: int | None, changed: RecipientProfile | None
) -> dict[str, Any]:
    """Compare whom the newest waiting documents are for, with today's profiles and with the change.

    Args:
        db: Active session. Nothing is written.
        tribe_id: The Tribe whose inbox is checked.
        actor: Who asks; documents they may not open are listed without a title.
        replaced_id: The profile that *changed* replaces, or that is removed.
        changed: The new state, not part of the session; ``None`` to try a removal.
    """
    stored = db.query(RecipientProfile).filter(RecipientProfile.tribe_id == tribe_id).all()
    planned = [row for row in stored if row.id != replaced_id] + ([changed] if changed is not None else [])
    records = (
        db.query(FileRecord)
        .filter(FileRecord.tribe_id == tribe_id, FileRecord.ocr_text.is_not(None), *pending_inbox_filter())
        .order_by(FileRecord.id.desc())
        .limit(PREVIEW_LIMIT)
        .all()
    )
    differences = []
    for record in records:
        before = recognise(db, tribe_id, str(record.ocr_text), stored)
        after = recognise(db, tribe_id, str(record.ocr_text), planned)
        if before != after:
            title = record.document_title or record.original_filename
            differences.append(
                {
                    "file_id": record.id,
                    "title": title if has_file_role(record, actor, db) else None,
                    "before": {"clear": before[0] == PEOPLE_CLEAR, "people": before[1]},
                    "after": {"clear": after[0] == PEOPLE_CLEAR, "people": after[1]},
                }
            )
    return {"checked": len(records), "changed": differences}

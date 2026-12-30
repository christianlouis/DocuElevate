"""Whom the letters of a scan that is not split yet are for (#1355, #1142).

Everything from a personal source belongs to the owner of the source. The address on a letter can still name another
member of the owner's Tribe, for example when one person scans the post of the whole home. This module reads the text
layer of the scan and says, page by page, whom the page names. It uses no AI. The split page shows
the result, and a person can correct it before it has an effect. For letters that are not part of a stack the owner of
the source can switch on that the result counts right away.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord, RecipientProfile, Tribe, UserIntegration
from app.utils.pass_on import address_to, takers
from app.utils.recipient_classifier import Profile, classify, profile_from_row
from app.utils.tribe_people import Person, tribe_people

logger = logging.getLogger(__name__)

SOURCE_SWITCH = "address_to_tribe"
"""Key in the settings of a personal source: letters that name one member of the owner's Tribe go to that member."""
NEW_FOR = timedelta(days=7)
"""Only new letters go to somebody on their own. Processing the archive again never moves an old one."""


def _profiles(db: Session, record: FileRecord, people: list[Person]) -> list[Profile]:
    """Return the identity profiles of *people*, from the Tribes they share with the owner of the scan."""
    owner = next((person for person in people if person.user_id == record.owner_id), None)
    if owner is None:
        return []
    known = {str(person.user_id) for person in people}
    rows = (
        db.query(RecipientProfile)
        .join(Tribe, Tribe.id == RecipientProfile.tribe_id)
        .filter(RecipientProfile.tribe_id.in_(owner.tribe_ids), Tribe.tenant_id == record.tenant_id)
        .all()
    )
    profiles = [
        profile for profile in map(profile_from_row, rows) if profile.people and known.issuperset(profile.people)
    ]
    described = {profile.user_id for profile in profiles if profile.kind == "person"}
    # Without a profile the name in the account has to do. A first name alone says too little.
    return profiles + [
        Profile(label=person.name, user_id=person.user_id, names=[person.name])
        for person in people
        if person.user_id not in described and len(person.name.split()) > 1
    ]


def people_by_page(db: Session, record: FileRecord, texts: list[str], people: list[Person]) -> list[list[str]]:
    """Return for every page the ids of those of *people* whom the page names for certain.

    A page that names nobody, or somebody only in passing, gets an empty list.
    """
    profiles = _profiles(db, record, people)
    if not profiles:
        return [[] for _ in texts]
    results = [classify(text, profiles) for text in texts]
    return [
        result.recipients if result.decision in ("auto", "shared") or result.several_certain else []
        for result in results
    ]


def _switched_on(db: Session, record: FileRecord) -> bool:
    raw = db.query(UserIntegration.config).filter(
        UserIntegration.id == record.source_integration_id, UserIntegration.owner_id == record.owner_id
    )
    config = json.loads(str(raw.scalar() or "{}"))
    return isinstance(config, dict) and config.get(SOURCE_SWITCH) is True


def is_new(record: FileRecord) -> bool:
    """Return whether a letter came in lately, so that it may go to somebody on its own."""
    created = record.created_at
    if not isinstance(created, datetime):
        return False
    created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created <= NEW_FOR


def may_hold_several(db: Session, file_id: int) -> bool:
    """Return whether a scan may hold several letters."""
    stack = db.query(DocumentSplitProposal.status).filter_by(file_id=file_id).scalar()
    return stack not in (None, "single", "skipped", "error")


def address_evidence(db: Session, record: FileRecord) -> dict[str, list[str]]:
    """Return what in the letter names each member of the owner's Tribe for certain, by the person's id."""
    if not record.owner_id:
        return {}
    profiles = _profiles(db, record, tribe_people(db, str(record.owner_id)))
    if not profiles:
        return {}
    result = classify(str(record.ocr_text or ""), profiles)
    if result.decision not in ("auto", "shared") and not result.several_certain:
        return {}
    found: dict[str, list[str]] = {}
    for profile in profiles:
        values = [one["value"] for one in result.evidence if one["profile"] == profile.label]
        for person in profile.people:
            if values and person in result.recipients:
                found[person] = list(dict.fromkeys([*found.get(person, []), *values]))
    return found


def address_by_source(db: Session, file_id: int) -> str | None:
    """Address a new letter to the one member of the owner's Tribe it names, when its source is set to do that.

    Left alone are private letters, letters somebody already decided about, and scans that may hold several letters.
    Never raises, because this must not block the delivery. Returns whom the letter went to.
    """
    try:
        record = db.get(FileRecord, file_id)
        if (
            record is None
            or record.source_integration_id is None
            or record.is_private
            or record.is_duplicate
            or record.tribe_intake
            or record.superseded_by_id is not None
            or not is_new(record)
            or not _switched_on(db, record)
        ):
            return None
        if db.query(DocumentRecipient.id).filter_by(file_id=file_id).first():
            return None
        if may_hold_several(db, file_id):
            return None  # the split page asks for every letter of the scan
        everyone = tribe_people(db, str(record.owner_id))
        owner = [person for person in everyone if person.user_id == record.owner_id]
        named = people_by_page(db, record, [str(record.ocr_text or "")], [*owner, *takers(db, record, everyone)])[0]
        if len(named) != 1 or named[0] == record.owner_id:
            return None
        added = address_to(db, record, named)
        db.commit()
        if added:
            logger.info("Document %s goes to the member of the Tribe it names", file_id)
        return added[0] if added else None
    except Exception as exc:  # noqa: BLE001 - the letter then stays with its owner
        db.rollback()
        logger.warning("Could not check whom file_id=%s is for: %s", file_id, type(exc).__name__)
        return None

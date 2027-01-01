"""End somebody's membership in a Tribe without taking their documents from them (#2113).

Owners read their documents only inside a current membership of the document's Tribe (``apply_owner_filter``). So when
a membership ends, the documents the person owns there move to their personal space, in the same transaction. The other
members no longer see them, unless a document was shared with them by name. Owner, privacy and named shares stay as
they are.

Post of a shared source that still waits for a person stays in the Tribe's inbox: it is formally owned by whoever
connected the source, but nobody has decided yet whose letter it is.

Every departure is stored in ``tribe_departures`` with the documents that moved, so that it can be taken back.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import datetime, timezone

from sqlalchemy import and_, not_, update
from sqlalchemy.orm import Query, Session

from app.models import AttentionItem, FileRecord, Tribe, TribeDeparture, TribeMembership
from app.utils.reading_grants import end_without_shared_tribe
from app.utils.trash import with_trashed
from app.utils.tribe_scope import ensure_personal_scope

logger = logging.getLogger(__name__)

#: Documents per statement, which keeps the number of SQL parameters low.
_BATCH = 500


class DepartureError(Exception):
    """A membership cannot be ended, or a departure cannot be taken back. ``code`` names the reason for the user interface."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _own_documents(db: Session, tribe_id: str, user_id: str) -> Query:
    """Return the ids of the documents that go along with *user_id*."""
    waits_for_a_person = and_(FileRecord.tribe_intake.is_(True), FileRecord.assignment_pending.is_(True))
    return db.query(FileRecord.id).filter(
        FileRecord.tribe_id == tribe_id, FileRecord.owner_id == user_id, not_(waits_for_a_person)
    )


def count_visible_to_others(db: Session, tribe_id: str, user_id: str) -> int:
    """Count the documents the other members lose sight of when *user_id* leaves.

    Private documents go along too, but how many there are is nobody else's business.
    """
    return _own_documents(db, tribe_id, user_id).filter(FileRecord.is_private.is_(False)).count()


def _batches(file_ids: list[int]) -> Iterator[list[int]]:
    for start in range(0, len(file_ids), _BATCH):
        yield file_ids[start : start + _BATCH]


def _move(db: Session, file_ids: list[int], tenant_id: str, tribe_id: str) -> None:
    """Put the documents, those in the trash included, and their open questions into another Tribe."""
    for batch in _batches(file_ids):
        db.execute(
            update(FileRecord.__table__)
            .where(FileRecord.__table__.c.id.in_(batch))
            .values(tenant_id=tenant_id, tribe_id=tribe_id, filing_tribe_id=None)
        )
        # Tribe admins find questions by the Tribe they carry, and a question names the document.
        db.query(AttentionItem).filter(AttentionItem.file_id.in_(batch), AttentionItem.tribe_id.isnot(None)).update(
            {AttentionItem.tribe_id: tribe_id}, synchronize_session=False
        )
    db.expire_all()


def end_membership(db: Session, membership: TribeMembership, *, removed_by: str | None) -> TribeDeparture:
    """Remove *membership* and move the person's own documents to their personal space.

    The caller checked that it may be removed (permission, last administrator), commits, and then calls
    :func:`refresh_search`.
    """
    user_id, tribe_id = str(membership.user_id), str(membership.tribe_id)
    tenant_id, personal_id = ensure_personal_scope(db, user_id, str(membership.tenant_id))
    if personal_id == tribe_id:
        raise DepartureError("personal_space")
    file_ids = [int(row.id) for row in with_trashed(_own_documents(db, tribe_id, user_id)).order_by(FileRecord.id)]
    departure = TribeDeparture(
        tribe_id=tribe_id,
        user_id=user_id,
        removed_by=removed_by,
        role=membership.role,
        file_ids=json.dumps(file_ids),
    )
    db.add(departure)
    db.delete(membership)
    db.flush()
    # Uploads on their way to the Tribe stay in the personal space, even if the person is invited again meanwhile.
    db.execute(
        update(FileRecord.__table__)
        .where(FileRecord.__table__.c.owner_id == user_id, FileRecord.__table__.c.filing_tribe_id == tribe_id)
        .values(filing_tribe_id=None)
    )
    _move(db, file_ids, tenant_id, personal_id)
    end_without_shared_tribe(db, user_id)
    logger.info("Membership ended in tribe=%s: %d document(s) moved to the personal space", tribe_id, len(file_ids))
    return departure


def moved_ids(departure: TribeDeparture) -> list[int]:
    """Return the documents that went along."""
    return [int(file_id) for file_id in json.loads(str(departure.file_ids))]


def returnable_ids(db: Session, departure: TribeDeparture) -> list[int]:
    """Return the documents of *departure* that can go back: still the person's, still in their personal space."""
    tribe = db.get(Tribe, departure.tribe_id)
    if tribe is None:
        raise DepartureError("no_tribe")
    _tenant, personal_id = ensure_personal_scope(db, str(departure.user_id), str(tribe.tenant_id))
    found: list[int] = []
    for batch in _batches(moved_ids(departure)):
        rows = db.query(FileRecord.id).filter(
            FileRecord.id.in_(batch), FileRecord.owner_id == departure.user_id, FileRecord.tribe_id == personal_id
        )
        found.extend(int(row.id) for row in with_trashed(rows).order_by(FileRecord.id))
    return found


def take_back(db: Session, departure: TribeDeparture) -> list[int]:
    """Move the documents of *departure* back into the Tribe. The person must be a member again.

    The other members then see those that are not private. Commit, then call :func:`refresh_search`.
    """
    if departure.undone_at is not None:
        raise DepartureError("already_undone")
    file_ids = returnable_ids(db, departure)
    member = db.query(TribeMembership).filter_by(tribe_id=departure.tribe_id, user_id=departure.user_id).first()
    if member is None:
        raise DepartureError("not_a_member")
    _move(db, file_ids, str(member.tenant_id), str(member.tribe_id))
    departure.undone_at = datetime.now(timezone.utc)  # type: ignore[assignment]
    return file_ids


def refresh_search(db: Session, departure: TribeDeparture, file_ids: list[int] | None = None) -> None:
    """Bring text search, vector index and cached counters in line. Call it after the commit."""
    from app.utils.file_privacy import queue_privacy_reconciliation
    from app.utils.start_page import invalidate_attention_counts

    people = db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == departure.tribe_id)
    for user_id in {str(departure.user_id), *(str(row.user_id) for row in people)}:
        invalidate_attention_counts(user_id)
    queue_privacy_reconciliation(moved_ids(departure) if file_ids is None else file_ids)

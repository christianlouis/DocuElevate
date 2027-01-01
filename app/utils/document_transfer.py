"""Hand a document to another member of a shared Tribe ("das ist Julias Dokument, nicht meins").

The owner of a document picks a fellow member of one of their Tribes. The
document moves into that Tribe and the member becomes its owner. Everything
that hangs on the old owner moves with it or is withdrawn:

* deadlines and payments (``DocumentFact``) and tax items follow the document,
  so the old owner stops getting reminders for someone else's bills;
* the old owner's named shares and public links are withdrawn;
* derived vector chunks still carry the old owner in their payload, so they are
  deleted and rebuilt for the new owner, and the search payload is refreshed.

``visibility`` decides who can read the document afterwards: ``"private"``
means only the new owner (the old owner loses access, as with any private
document of another person), ``"tribe"`` means every member of the Tribe.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AssignmentHit,
    DocumentFact,
    DocumentRecipient,
    EmergencyDocument,
    FileRecord,
    FileShare,
    SharedLink,
    TaxItem,
    Tribe,
    TribeMembership,
    UserProfile,
)
from app.services.matters import follow_owner
from app.services.paper_originals import drop_foreign
from app.utils.file_privacy import apply_privacy_decision, queue_privacy_reconciliation
from app.utils.pass_on import REASON_ADDRESSEE
from app.utils.processing_logs import delete_password_logs
from app.utils.storage_link_end import end_soon
from app.utils.tax_places import PERSON_PREFIX, PROPERTY_PREFIX

logger = logging.getLogger(__name__)

Visibility = Literal["private", "tribe"]


@dataclass
class TransferResult:
    """What a transfer changed, for the API response and the follow-up work."""

    moved_ids: list[int] = field(default_factory=list)
    previous_owners: dict[int, str | None] = field(default_factory=dict)


def transfer_targets(db: Session, actor_id: str) -> list[dict[str, str]]:
    """Members the actor can hand documents to: everyone else in the actor's Tribes.

    A personal Tribe has only its owner, so it never shows up here. Names come
    from the members' profiles and are for display only.
    """
    actor_tribes = [
        row.tribe_id for row in db.query(TribeMembership.tribe_id).filter(TribeMembership.user_id == actor_id).all()
    ]
    if not actor_tribes:
        return []
    rows = (
        db.query(TribeMembership.tribe_id, TribeMembership.user_id, Tribe.name)
        .join(Tribe, Tribe.id == TribeMembership.tribe_id)
        .filter(TribeMembership.tribe_id.in_(actor_tribes), TribeMembership.user_id != actor_id)
        .order_by(Tribe.name.asc(), TribeMembership.created_at.asc(), TribeMembership.user_id.asc())
        .all()
    )
    user_ids = {row.user_id for row in rows}
    names = {
        p.user_id: p.display_name
        for p in db.query(UserProfile.user_id, UserProfile.display_name).filter(UserProfile.user_id.in_(user_ids))
        if p.display_name
    }
    return [
        {
            "tribe_id": row.tribe_id,
            "tribe_name": row.name,
            "user_id": row.user_id,
            "name": names.get(row.user_id) or row.user_id,
        }
        for row in rows
    ]


def can_transfer_to(db: Session, actor_id: str, tribe_id: str, target_id: str) -> bool:
    """True when actor and target are both members of *tribe_id* and are different people."""
    if not target_id or target_id == actor_id:
        return False
    found = {
        row.user_id
        for row in db.query(TribeMembership.user_id).filter(
            TribeMembership.tribe_id == tribe_id, TribeMembership.user_id.in_([actor_id, target_id])
        )
    }
    return found == {actor_id, target_id}


def transfer(
    db: Session,
    records: list[FileRecord],
    *,
    actor_id: str,
    tribe: Tribe,
    target_id: str,
    visibility: Visibility,
) -> TransferResult:
    """Move *records* to *target_id* inside *tribe*. The caller checked ownership and commits."""
    result = TransferResult()
    if not records:
        return result
    file_ids = [int(r.id) for r in records]
    for record in records:
        result.previous_owners[int(record.id)] = record.owner_id

    # Old-owner payloads in the vector index would keep matching the old owner.
    drop_vector_chunks(records)

    for record in records:
        old_owner = record.owner_id
        record.owner_id = target_id
        record.tenant_id = tribe.tenant_id
        record.tribe_id = tribe.id
        record.filing_tribe_id = None
        record.assignment_pending = False
        from app.utils.attention_items import KIND_ASSIGN, STATE_OBSOLETE, close_for_file

        close_for_file(db, KIND_ASSIGN, int(record.id), state=STATE_OBSOLETE)
        apply_privacy_decision(
            db,
            record,
            is_private=visibility == "private",
            source="manual",
            manual_override=visibility == "private",
            decision_owner_id=actor_id,
        )
        if old_owner:
            db.query(DocumentFact).filter(DocumentFact.file_id == record.id, DocumentFact.owner_id == old_owner).update(
                # The old owner's bank statement is nothing the new owner may see.
                {DocumentFact.owner_id: target_id, DocumentFact.paid_on: None, DocumentFact.paid_line_id: None},
                synchronize_session=False,
            )
            db.query(TaxItem).filter(TaxItem.file_id == record.id, TaxItem.owner_id == old_owner).update(
                {TaxItem.owner_id: target_id}, synchronize_session=False
            )
            # People without an account and properties are the old owner's settings.
            db.query(TaxItem).filter(
                TaxItem.file_id == record.id,
                (TaxItem.person_owner_id == old_owner)
                | TaxItem.person_owner_id.startswith(PERSON_PREFIX)
                | TaxItem.person_owner_id.startswith(PROPERTY_PREFIX),
            ).update({TaxItem.person_owner_id: target_id}, synchronize_session=False)
            # Rules and answers of the old owner say nothing about the new owner's letters.
            db.query(AssignmentHit).filter(AssignmentHit.file_id == record.id).delete(synchronize_session=False)
        drop_foreign(db, record)  # the number on the paper belongs to the folders of the Tribe it leaves
        follow_owner(db, record)  # out of the old owner's matter, into one of the new owner
        result.moved_ids.append(int(record.id))

    # Shares and links were the old owner's decisions; the new owner starts clean.
    db.query(FileShare).filter(FileShare.file_id.in_(file_ids)).delete(synchronize_session=False)
    db.query(SharedLink).filter(SharedLink.file_id.in_(file_ids), SharedLink.is_active.is_(True)).update(
        {SharedLink.is_active: False, SharedLink.revoked_at: datetime.now(timezone.utc)}, synchronize_session=False
    )
    end_soon(db, file_ids)
    db.query(EmergencyDocument).filter(EmergencyDocument.file_id.in_(file_ids)).delete(synchronize_session=False)
    # The new owner no longer needs a recipient copy entry, and whom the old owner said the letter is for is over.
    db.query(DocumentRecipient).filter(
        DocumentRecipient.file_id.in_(file_ids),
        or_(DocumentRecipient.user_id == target_id, DocumentRecipient.reason == REASON_ADDRESSEE),
    ).delete(synchronize_session=False)
    delete_password_logs(db, file_ids)
    return result


def after_commit(db: Session, result: TransferResult, *, target_id: str, deliver: bool) -> int:
    """Refresh derived stores, learn identifiers, and deliver copies. Returns queued deliveries."""
    if not result.moved_ids:
        return 0
    from app.utils.start_page import invalidate_attention_counts

    for owner in {target_id, *result.previous_owners.values()}:
        invalidate_attention_counts(owner)
    queue_privacy_reconciliation(result.moved_ids)
    if settings.vector_index_enabled:
        queue_vector_reindex(result.moved_ids)
    _learn(db, result.moved_ids)
    return _deliver(db, result.moved_ids, target_id) if deliver else 0


def drop_vector_chunks(records: list[FileRecord]) -> None:
    if not settings.vector_index_enabled:
        return
    from collections import defaultdict

    from app.utils.vector_index import QdrantVectorIndex

    by_owner: dict[str | None, list[int]] = defaultdict(list)
    for record in records:
        by_owner[record.owner_id].append(int(record.id))
    try:
        index = QdrantVectorIndex()
        for owner, ids in by_owner.items():
            index.delete_documents(ids, owner_id=owner)
    except Exception as exc:  # noqa: BLE001 - the database stays the authority for access
        logger.warning("Could not delete old vector chunks before a transfer: %s", type(exc).__name__)


def queue_vector_reindex(file_ids: list[int]) -> None:
    from app.tasks.vector_index import index_document_vectors

    for file_id in file_ids:
        try:
            index_document_vectors.delay(file_id)
        except Exception as exc:  # noqa: BLE001 - search catches up on the next reindex
            logger.warning("Could not queue vector reindex for file_id=%s: %s", file_id, type(exc).__name__)


def _learn(db: Session, file_ids: list[int]) -> None:
    """Remember the numbers of documents that now belong to exactly one person of a shared Tribe."""
    from app.utils.learned_identifiers import learn

    try:
        learned = 0
        for record in db.query(FileRecord).filter(FileRecord.id.in_(file_ids)).all():
            learned += learn(db, record, assigned=True)
        if learned:
            db.commit()
    except Exception as exc:  # noqa: BLE001 - learning is a bonus, the transfer stands
        db.rollback()
        logger.warning("Could not learn identifiers after a transfer: %s", type(exc).__name__)


def _deliver(db: Session, file_ids: list[int], target_id: str) -> int:
    """Queue a copy to the new owner's own destinations for each processed document."""
    from app.tasks.send_to_all import get_user_destination_count, send_to_user_destinations

    try:
        if get_user_destination_count(target_id) <= 0:
            return 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read destinations of the new owner: %s", type(exc).__name__)
        return 0
    queued = 0
    rows = db.query(FileRecord.id, FileRecord.processed_file_path).filter(FileRecord.id.in_(file_ids)).all()
    for row in rows:
        path = row.processed_file_path
        if not path or not os.path.isfile(path):
            continue
        try:
            send_to_user_destinations.delay(path, target_id, row.id, from_tribe=True)
            queued += 1
        except Exception as exc:  # noqa: BLE001 - the transfer stands, delivery can be repeated
            logger.warning("Could not queue delivery for transferred file_id=%s: %s", row.id, type(exc).__name__)
    return queued

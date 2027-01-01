"""Tribe inbox: documents from a Tribe source that no separator sheet assigned (#1487).

Only admins and routing managers of the Tribe see the inbox (#1146). They hand each document to one or more
members (the first one owns it) or to the whole Tribe. Until then the document
is private and goes to the Tribe admins' own destinations.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.tribes import _current_user_id, _require_routing
from app.config import settings
from app.database import get_db
from app.models import FileRecord, LearnedIdentifier
from app.services.outgoing_webhook import queue_tribe_webhooks
from app.utils.document_transfer import drop_vector_chunks, queue_vector_reindex
from app.utils.learned_identifiers import learn, suggest
from app.utils.protection import rank
from app.utils.tribe_history import NUMBER_FORGOTTEN, number_state, record_change
from app.utils.tribe_inbox import (
    AUDIENCE_TRIBE,
    REASON_TRIBE_ASSIGNMENT,
    assign,
    members,
    pending_admins,
    pending_inbox_filter,
)
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tribes/{tribe_id}/inbox", tags=["Tribe inbox"])
DbSession = Annotated[Session, Depends(get_db)]


class AssignBody(BaseModel):
    """Members to give the document to (the first one owns it), or ``everyone`` for the whole Tribe."""

    user_ids: list[Annotated[str, Field(min_length=1, max_length=255)]] = Field(default=[], max_length=20)
    everyone: bool = False


def _pending_query(db: Session, tribe_id: str):
    return db.query(FileRecord).filter(FileRecord.tribe_id == tribe_id, *pending_inbox_filter())


@router.get("")
def list_inbox(
    request: Request,
    tribe_id: str,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Documents of the Tribe's shared sources that wait for an assignment (Tribe admins and routing managers)."""
    actor = _current_user_id(request)
    _require_routing(db, tribe_id, actor)
    query = _pending_query(db, tribe_id)
    total = query.count()
    rows = query.order_by(FileRecord.created_at.desc(), FileRecord.id.desc()).offset(offset).limit(limit).all()
    items = []
    for row in rows:
        can_open = has_file_role(row, actor, db)
        # Whoever only distributes the post does not learn what a confidential letter is about (#1577).
        named = can_open or row.protection_level is None or rank(row.protection_level) < rank("D1")
        items.append(
            {
                "file_id": row.id,
                "title": (row.document_title or row.original_filename) if named else None,
                "original_filename": row.original_filename if named else None,
                "can_open": can_open,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "suggestion": suggest(db, row),
            }
        )
    return {"total": total, "members": members(db, tribe_id), "items": items}


@router.post("/{file_id}/assign")
def assign_document(request: Request, tribe_id: str, file_id: int, body: AssignBody, db: DbSession) -> dict[str, Any]:
    """Hand a waiting document to members or the whole Tribe, then deliver it to them."""
    actor = _current_user_id(request)
    _require_routing(db, tribe_id, actor)
    record = _pending_query(db, tribe_id).filter(FileRecord.id == file_id).first()
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found in this Tribe inbox")
    tribe_members = set(members(db, tribe_id))
    if not body.everyone and (not body.user_ids or not set(body.user_ids) <= tribe_members):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose members of this Tribe or everyone")
    return hand_over(db, record, list(body.user_ids), everyone=body.everyone, actor=actor, channel="web")


def hand_over(
    db: Session,
    record: FileRecord,
    user_ids: list[str],
    *,
    everyone: bool,
    actor: str | None,
    channel: str,
) -> dict[str, Any]:
    """Give a waiting document to *user_ids* (first owns it) or the whole Tribe, then deliver it.

    Shared by the inbox page and the question model (#1585); the caller checked that *actor* may distribute in
    the record's Tribe and that *user_ids* are its members. Commits.
    """
    from app.utils.attention_items import KIND_ASSIGN, close_for_file

    file_id = int(record.id)
    already = {record.owner_id, *pending_admins(db, record)}
    previous_owner = record.owner_id
    if not everyone:
        # Vector chunks carry the inbox owner; drop them before the owner changes.
        drop_vector_chunks([record])
    targets = assign(
        db,
        record,
        audience=AUDIENCE_TRIBE if everyone else "person",
        people=list(user_ids),
        reason=REASON_TRIBE_ASSIGNMENT,
        actor=actor,
    )
    close_for_file(db, KIND_ASSIGN, file_id, actor=actor, channel=channel)
    db.commit()
    logger.info("Tribe inbox document %s assigned to %d people", file_id, len(targets))
    if record.owner_id != previous_owner and settings.vector_index_enabled:
        queue_vector_reindex([file_id])
    try:
        if learn(db, record):
            db.commit()
    except Exception as exc:  # noqa: BLE001 - learning is a bonus, the assignment stands
        db.rollback()
        logger.warning("Could not learn identifiers from file_id=%s: %s", file_id, type(exc).__name__)
    others = [t for t in targets if t not in already]
    if settings.duplicate_check_enabled and not everyone and targets and record.processed_file_path:
        # Only now it is known in whose archive to look (#2155). The task delivers it, or asks that person first.
        from app.tasks.duplicate_check import check_tribe_post

        check_tribe_post.delay(file_id, others)
        queued = len(others)
    else:
        queued = _deliver_now(record, others)
    return {"file_id": file_id, "owner_id": record.owner_id, "recipients": targets, "deliveries_queued": queued}


def _deliver_now(record: FileRecord, people: list[str]) -> int:
    """Queue copies for people who did not get the document yet, if it is already processed.

    A document still in processing needs nothing here: its delivery reads the
    new owner and recipients when it runs.
    """
    path = record.processed_file_path
    if not path or not os.path.isfile(path):
        return 0
    # The document waited without going to the Tribe's webhooks (#1558); now it has its people.
    queue_tribe_webhooks(int(record.id))
    if not people:
        return 0
    from app.tasks.send_to_all import get_user_destination_count, send_to_user_destinations

    queued = 0
    for person in people:
        try:
            if get_user_destination_count(person) > 0:
                send_to_user_destinations.delay(path, person, record.id)
                queued += 1
        except Exception as exc:  # noqa: BLE001 - the assignment stands, delivery can be repeated
            logger.warning("Could not queue delivery for assigned file_id=%s: %s", record.id, type(exc).__name__)
    return queued


@router.get("/learned")
def list_learned(request: Request, tribe_id: str, db: DbSession) -> list[dict[str, Any]]:
    """Numbers the Tribe learned per member: kind and last four characters only (Tribe admins and routing managers)."""
    _require_routing(db, tribe_id, _current_user_id(request))
    rows = (
        db.query(LearnedIdentifier)
        .filter(LearnedIdentifier.tribe_id == tribe_id)
        .order_by(LearnedIdentifier.user_id, LearnedIdentifier.kind, LearnedIdentifier.id)
        .all()
    )
    counts = Counter(r.digest for r in rows)
    shared = {d for d, n in counts.items() if n > 1}
    return [
        {
            "id": r.id,
            "user_id": r.user_id,
            "kind": r.kind,
            "hint": r.hint,
            "hits": r.hits,
            "ambiguous": r.digest in shared,
            "source_file_id": r.source_file_id,
        }
        for r in rows
    ]


@router.delete("/learned/{learned_id}", status_code=status.HTTP_204_NO_CONTENT)
def forget_learned(request: Request, tribe_id: str, learned_id: int, db: DbSession) -> None:
    """Forget one learned number, for example a company IBAN that says nothing about the person."""
    actor = _current_user_id(request)
    _require_routing(db, tribe_id, actor)
    row = db.get(LearnedIdentifier, learned_id)
    if row is None or row.tribe_id != tribe_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    record_change(
        db,
        tribe_id,
        NUMBER_FORGOTTEN,
        actor=actor,
        target=row.id,
        person=str(row.user_id),
        before=number_state(row),
    )
    db.delete(row)
    db.commit()

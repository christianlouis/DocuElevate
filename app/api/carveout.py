"""Tribe admin API for recipient profiles and the carve-out dry run (#1143, #1145)."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.tribes import _current_user_id, _require_admin, _require_routing
from app.database import get_db
from app.models import (
    CarveoutDelivery,
    FileRecord,
    RecipientClassification,
    RecipientProfile,
    TribeMembership,
    TribeRoutingChange,
)
from app.tasks.carveout import carveout_deliver, carveout_dry_run, report
from app.utils import tribe_history
from app.utils.carveout_delivery import confirm, delivery_report, delivery_rows, report_csv, withdraw
from app.utils.i18n import detect_language, translate
from app.utils.intake_people import preview_change

router = APIRouter(prefix="/tribes/{tribe_id}/carveout", tags=["Tribe carve-out"])
DbSession = Annotated[Session, Depends(get_db)]

_LIST_FIELDS = tribe_history.LIST_FIELDS
ShortList = Annotated[list[Annotated[str, Field(min_length=1, max_length=255)]], Field(max_length=50)]


class ProfileBody(BaseModel):
    """A person (``user_id``) or a household (``member_ids``) and the signals that identify them."""

    kind: Literal["person", "household"] = "person"
    label: str = Field(min_length=1, max_length=255)
    user_id: str | None = Field(default=None, max_length=255)
    names: ShortList = []
    aliases: ShortList = []
    emails: ShortList = []
    identifiers: ShortList = []
    addresses: ShortList = []
    member_ids: ShortList = []


def _members(db: Session, tribe_id: str) -> set[str]:
    return {row.user_id for row in db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == tribe_id)}


def _validate(db: Session, tribe_id: str, body: ProfileBody) -> None:
    members = _members(db, tribe_id)
    if body.kind == "person":
        if not body.user_id or body.user_id not in members:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A person profile needs a member of this Tribe")
        if body.member_ids:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "member_ids are only for households")
    elif body.user_id or not body.member_ids or not set(body.member_ids) <= members:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "A household lists members of this Tribe")


def _payload(row: RecipientProfile) -> dict[str, Any]:
    return {"id": row.id, **tribe_history.profile_state(row)}


def _apply(row: RecipientProfile, body: ProfileBody, actor: str) -> None:
    row.kind = body.kind
    row.label = body.label.strip()
    row.user_id = body.user_id if body.kind == "person" else None
    for name in _LIST_FIELDS:
        setattr(row, name, json.dumps([v.strip() for v in getattr(body, name)], ensure_ascii=False))
    row.updated_by = actor


def _admin(request: Request, db: Session, tribe_id: str) -> str:
    actor = _current_user_id(request)
    _require_admin(db, tribe_id, actor)
    return actor


def _router_of_mail(request: Request, db: Session, tribe_id: str) -> tuple[str, bool]:
    """Return the caller and whether they are a Tribe admin; routing managers may keep the profiles too (#1146)."""
    actor = _current_user_id(request)
    return actor, _require_routing(db, tribe_id, actor).role == "admin"


@router.get("/profiles")
def list_profiles(request: Request, tribe_id: str, db: DbSession) -> list[dict[str, Any]]:
    """List the Tribe's identity profiles (Tribe admins and routing managers)."""
    _router_of_mail(request, db, tribe_id)
    rows = db.query(RecipientProfile).filter(RecipientProfile.tribe_id == tribe_id).order_by(RecipientProfile.id)
    return [_payload(row) for row in rows]


@router.post("/profiles", status_code=status.HTTP_201_CREATED)
def create_profile(request: Request, tribe_id: str, body: ProfileBody, db: DbSession) -> dict[str, Any]:
    """Add a person or household profile."""
    actor, _ = _router_of_mail(request, db, tribe_id)
    _validate(db, tribe_id, body)
    row = RecipientProfile(tribe_id=tribe_id)
    _apply(row, body, actor)
    db.add(row)
    db.flush()
    tribe_history.record_change(
        db,
        tribe_id,
        tribe_history.PROFILE_CREATED,
        actor=actor,
        target=row.id,
        person=body.user_id,
        after=tribe_history.profile_state(row),
    )
    db.commit()
    return _payload(row)


def _own_profile(db: Session, tribe_id: str, profile_id: int) -> RecipientProfile:
    row = db.get(RecipientProfile, profile_id)
    if row is None or row.tribe_id != tribe_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Profile not found")
    return row


@router.put("/profiles/{profile_id}")
def update_profile(
    request: Request, tribe_id: str, profile_id: int, body: ProfileBody, db: DbSession
) -> dict[str, Any]:
    """Replace a profile."""
    actor, _ = _router_of_mail(request, db, tribe_id)
    row = _own_profile(db, tribe_id, profile_id)
    _validate(db, tribe_id, body)
    before = tribe_history.profile_state(row)
    _apply(row, body, actor)
    after = tribe_history.profile_state(row)
    if after != before:
        tribe_history.record_change(
            db,
            tribe_id,
            tribe_history.PROFILE_UPDATED,
            actor=actor,
            target=row.id,
            person=row.user_id,
            before=before,
            after=after,
        )
    db.commit()
    return _payload(row)


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_profile(request: Request, tribe_id: str, profile_id: int, db: DbSession) -> None:
    """Remove a profile. The history can bring it back."""
    actor, _ = _router_of_mail(request, db, tribe_id)
    row = _own_profile(db, tribe_id, profile_id)
    tribe_history.record_change(
        db,
        tribe_id,
        tribe_history.PROFILE_DELETED,
        actor=actor,
        target=row.id,
        person=row.user_id,
        before=tribe_history.profile_state(row),
    )
    db.delete(row)
    db.commit()


class PreviewBody(BaseModel):
    """A change to try: a new profile, a changed one (``profile_id``), or one to remove (``profile`` empty)."""

    profile_id: int | None = None
    profile: ProfileBody | None = None


@router.post("/profiles/preview")
def preview_profile(request: Request, tribe_id: str, body: PreviewBody, db: DbSession) -> dict[str, Any]:
    """Show which waiting inbox documents would be recognised differently. Stores and assigns nothing (#1146)."""
    actor, _ = _router_of_mail(request, db, tribe_id)
    if body.profile_id is None and body.profile is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to preview")
    if body.profile_id is not None:
        _own_profile(db, tribe_id, body.profile_id)
    changed: RecipientProfile | None = None
    if body.profile is not None:
        _validate(db, tribe_id, body.profile)
        changed = RecipientProfile(tribe_id=tribe_id)  # never added to the session
        _apply(changed, body.profile, actor)
    return preview_change(db, tribe_id, actor, replaced_id=body.profile_id, changed=changed)


@router.get("/history")
def list_history(
    request: Request,
    tribe_id: str,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """What was changed or decided about the Tribe's shared post, by whom, newest first (#1146)."""
    _, admin = _router_of_mail(request, db, tribe_id)
    return tribe_history.list_changes(db, tribe_id, admin=admin, limit=limit, offset=offset)


@router.post("/history/{change_id}/undo")
def undo_change(request: Request, tribe_id: str, change_id: int, db: DbSession) -> dict[str, Any]:
    """Take one change of the rules back. Documents that were handed over stay with their owner."""
    actor, admin = _router_of_mail(request, db, tribe_id)
    change = db.get(TribeRoutingChange, change_id)
    if change is None or change.tribe_id != tribe_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Change not found")
    if change.action in tribe_history.ADMIN_ONLY and not admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tribe administrator access is required")
    try:
        row = tribe_history.undo(db, change, actor)
        db.commit()
    except (tribe_history.CannotUndo, IntegrityError) as exc:
        db.rollback()
        reason = str(exc) if isinstance(exc, tribe_history.CannotUndo) else "done"
        raise HTTPException(
            status.HTTP_409_CONFLICT, translate(f"tribe_history.cannot_{reason}", detect_language(request))
        ) from None
    return {"id": row.id, "undoes": change_id}


@router.post("/dry-run", status_code=status.HTTP_202_ACCEPTED)
def start_dry_run(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Check the caller's own documents against the profiles. Changes nothing but the stored results."""
    actor = _admin(request, db, tribe_id)
    if db.query(RecipientProfile.id).filter(RecipientProfile.tribe_id == tribe_id).first() is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Add at least one profile first")
    task = carveout_dry_run.delay(tribe_id=tribe_id, run_by=actor)
    return {"status": "queued", "task_id": task.id}


@router.get("/report")
def get_report(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Counts of the caller's dry run: per decision, per category and per person."""
    actor = _admin(request, db, tribe_id)
    return report(db, tribe_id, actor)


@router.get("/results")
def list_results(
    request: Request,
    tribe_id: str,
    db: DbSession,
    decision: Literal["auto", "shared", "review", "unmatched"] | None = None,
    person: Annotated[str | None, Query(max_length=255)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    """The caller's classified documents, with the evidence for each decision."""
    actor = _admin(request, db, tribe_id)
    query = (
        db.query(RecipientClassification, FileRecord)
        .join(FileRecord, FileRecord.id == RecipientClassification.file_id)
        .filter(
            RecipientClassification.tribe_id == tribe_id,
            RecipientClassification.run_by == actor,
            FileRecord.owner_id == actor,
        )
    )
    if decision:
        query = query.filter(RecipientClassification.decision == decision)
    if person:
        query = query.filter(RecipientClassification.recipients.contains(json.dumps(person)))
    rows = query.order_by(RecipientClassification.file_id).offset(offset).limit(limit).all()
    return [
        {
            "file_id": record.id,
            "title": record.document_title or record.original_filename,
            "decision": row.decision,
            "category": row.category,
            "confidence": row.confidence,
            "recipients": json.loads(row.recipients or "[]"),
            "confirmed_recipients": (
                json.loads(row.confirmed_recipients) if row.confirmed_recipients is not None else None
            ),
            "evidence": json.loads(row.evidence or "[]"),
        }
        for row, record in rows
    ]


class DecisionBody(BaseModel):
    """Whom the listed documents are for. An empty list means "not for anyone else"."""

    file_ids: list[int] = Field(min_length=1, max_length=500)
    people: Annotated[list[Annotated[str, Field(min_length=1, max_length=255)]], Field(max_length=20)] = []


@router.post("/decisions")
def decide(request: Request, tribe_id: str, body: DecisionBody, db: DbSession) -> dict[str, Any]:
    """Confirm or correct whom each listed document is for (#1145).

    Only explicitly listed documents are changed, so health and financial
    documents are confirmed only from a list the admin can see. The decision
    survives a new dry run.
    """
    actor = _admin(request, db, tribe_id)
    unknown = set(body.people) - _members(db, tribe_id)
    if unknown:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only members of this Tribe can receive copies")
    rows = (
        db.query(RecipientClassification)
        .join(FileRecord, FileRecord.id == RecipientClassification.file_id)
        .filter(
            RecipientClassification.tribe_id == tribe_id,
            RecipientClassification.run_by == actor,
            FileRecord.owner_id == actor,
            RecipientClassification.file_id.in_(set(body.file_ids)),
        )
        .all()
    )
    if len(rows) != len(set(body.file_ids)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found in this carve-out")
    count = confirm(db, rows, body.people, actor)
    db.commit()
    return {"updated": count}


@router.post("/deliver", status_code=status.HTTP_202_ACCEPTED)
def start_delivery(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Queue copies of every decided document to each person's own destinations (copies only)."""
    actor = _admin(request, db, tribe_id)
    task = carveout_deliver.delay(tribe_id=tribe_id, run_by=actor)
    return {"status": "queued", "task_id": task.id}


@router.get("/deliveries")
def get_deliveries(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Delivered, waiting and failed copies per person, with the reason for each failure."""
    actor = _admin(request, db, tribe_id)
    return delivery_report(db, tribe_id, actor)


@router.get("/deliveries.csv")
def download_deliveries(request: Request, tribe_id: str, db: DbSession) -> Response:
    """The delivery report as a CSV file."""
    actor = _admin(request, db, tribe_id)
    return Response(
        content=report_csv(delivery_rows(db, tribe_id, actor)),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="carveout-deliveries.csv"'},
    )


@router.post("/deliveries/{delivery_id}/withdraw")
def withdraw_delivery(request: Request, tribe_id: str, delivery_id: int, db: DbSession) -> dict[str, Any]:
    """Mark a copy as withdrawn. The file in the person's storage stays; the report says where it is."""
    actor = _admin(request, db, tribe_id)
    delivery = db.get(CarveoutDelivery, delivery_id)
    if delivery is None or delivery.tribe_id != tribe_id or delivery.run_by != actor:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Delivery not found")
    withdraw(db, delivery)
    db.commit()
    return {"status": "withdrawn", "id": delivery_id}

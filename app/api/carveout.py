"""Tribe admin API for recipient profiles and the carve-out dry run (#1143, #1145)."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.tribes import _current_user_id, _require_admin
from app.database import get_db
from app.models import CarveoutDelivery, FileRecord, RecipientClassification, RecipientProfile, TribeMembership
from app.tasks.carveout import carveout_deliver, carveout_dry_run, report
from app.utils.carveout_delivery import confirm, delivery_report, delivery_rows, report_csv, withdraw

router = APIRouter(prefix="/tribes/{tribe_id}/carveout", tags=["Tribe carve-out"])
DbSession = Annotated[Session, Depends(get_db)]

_LIST_FIELDS = ("names", "aliases", "emails", "identifiers", "addresses", "member_ids")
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
    data: dict[str, Any] = {"id": row.id, "kind": row.kind, "label": row.label, "user_id": row.user_id}
    for name in _LIST_FIELDS:
        try:
            data[name] = json.loads(getattr(row, name) or "[]")
        except ValueError:
            data[name] = []
    return data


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


@router.get("/profiles")
def list_profiles(request: Request, tribe_id: str, db: DbSession) -> list[dict[str, Any]]:
    """List the Tribe's identity profiles (Tribe admins only)."""
    _admin(request, db, tribe_id)
    rows = db.query(RecipientProfile).filter(RecipientProfile.tribe_id == tribe_id).order_by(RecipientProfile.id)
    return [_payload(row) for row in rows]


@router.post("/profiles", status_code=status.HTTP_201_CREATED)
def create_profile(request: Request, tribe_id: str, body: ProfileBody, db: DbSession) -> dict[str, Any]:
    """Add a person or household profile."""
    actor = _admin(request, db, tribe_id)
    _validate(db, tribe_id, body)
    row = RecipientProfile(tribe_id=tribe_id)
    _apply(row, body, actor)
    db.add(row)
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
    actor = _admin(request, db, tribe_id)
    row = _own_profile(db, tribe_id, profile_id)
    _validate(db, tribe_id, body)
    _apply(row, body, actor)
    db.commit()
    return _payload(row)


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_profile(request: Request, tribe_id: str, profile_id: int, db: DbSession) -> None:
    """Remove a profile."""
    _admin(request, db, tribe_id)
    db.delete(_own_profile(db, tribe_id, profile_id))
    db.commit()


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

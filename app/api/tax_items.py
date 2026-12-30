"""Tax relevance of documents (#1529): read, mark, confirm, change and remove tax items."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, FILE_SHARE_ROLE_VIEWER, FileRecord, TaxItem
from app.tasks.agent_sidecar import property_memberships, queue_property_index, queue_sidecar_refresh
from app.utils.agent_access import tax_item_for_token
from app.utils.own_invoices import correct_suggestions
from app.utils.projects import ProjectError
from app.utils.receipt_inbox import queue_after_confirm
from app.utils.start_page import own_files
from app.utils.tax_categories import MAX_YEAR, MIN_YEAR, PURPOSES, TRAVEL_KINDS, categories, normalize_category
from app.utils.tax_items import STATUSES, item_to_dict
from app.utils.tax_learning import set_group, settle
from app.utils.tax_places import place_by_hand
from app.utils.tax_review import after_answers
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role

router = APIRouter(tags=["tax"])
MAX_ANSWERS = 500
DbSession = Annotated[Session, Depends(get_db)]


class TaxItemBody(BaseModel):
    """Fields a person may set; unset fields stay as they are."""

    model_config = ConfigDict(extra="forbid")

    tax_year: int | None = Field(default=None, ge=MIN_YEAR, le=MAX_YEAR)
    category: str | None = None
    person_owner_id: str | None = Field(default=None, max_length=255)
    amount_cents: int | None = Field(default=None, ge=0, le=10**10)
    note: str | None = Field(default=None, max_length=300)
    status: str | None = None
    purpose: str | None = None
    project_label: str | None = Field(default=None, max_length=120)
    share_percent: int | None = Field(default=None, ge=0, le=100)
    reason: str | None = Field(default=None, max_length=300)
    travel_kind: str | None = None
    #: Whose return or which property, one of ``app.utils.tax_places.choices``; sets person and object together.
    place: str | None = Field(default=None, max_length=64)


def _by_token(request: Request) -> bool:
    """True when the caller authenticated with an API token (an agent), not a browser session."""
    return bool(getattr(request.state, "api_token_user", None))


def _file(request: Request, db: Session, file_id: int, role: str) -> FileRecord:
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None or not has_file_role(record, get_current_owner_id(request), db, minimum_role=role):
        raise HTTPException(status_code=404, detail="Document not found")
    return record


def _item(request: Request, db: Session, item_id: int) -> TaxItem:
    item = db.get(TaxItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Tax item not found")
    _file(request, db, item.file_id, FILE_SHARE_ROLE_EDITOR)
    return item


def _clean_extras(data: dict[str, Any]) -> None:
    """Validate purpose, travel kind, share and the free texts of #1581 in place."""
    if data.get("purpose") is not None and data["purpose"] not in PURPOSES:
        raise HTTPException(status_code=422, detail="Unknown purpose")
    if data.get("travel_kind") is not None and data["travel_kind"] not in TRAVEL_KINDS:
        raise HTTPException(status_code=422, detail="Unknown travel kind")
    if "share_percent" in data and data["share_percent"] is None:
        data["share_percent"] = 100
    for key in ("project_label", "reason"):
        if isinstance(data.get(key), str):
            data[key] = " ".join(data[key].split()) or None


EXTRA_FIELDS = ("amount_cents", "note", "purpose", "project_label", "share_percent", "reason", "travel_kind")


def _refresh_property_years(db: Session, file_id: int, before: set[tuple[str, int]]) -> None:
    """Rewrite the property year files a tax entry change moved the document out of or into (#1621)."""
    record = db.get(FileRecord, file_id)
    if record is not None:
        queue_property_index(record.owner_id, before ^ property_memberships(db, file_id))


def _apply(item: TaxItem, body: TaxItemBody, db: Session | None = None) -> None:
    data = body.model_dump(exclude_unset=True)
    place = data.pop("place", None)
    if place is not None and db is not None:
        try:
            place_by_hand(db, item, place)
        except ProjectError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    if "category" in data:
        category = normalize_category(data["category"])
        if category is None or category not in categories():
            raise HTTPException(status_code=422, detail="Unknown category")
        data["category"] = category
    if "status" in data and data["status"] not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    _clean_extras(data)
    if data.get("tax_year") is None:
        data.pop("tax_year", None)
    if data.get("category") is None:
        data.pop("category", None)
    if "category" in data:
        set_group(item, data.pop("category"))
    if data.get("status", "suggested") != "suggested" or item.source != "ai":
        settle(item)
    for key, value in data.items():
        setattr(item, key, value)
    if item.category != "travel":
        item.travel_kind = None


@router.get("/files/{file_id}/tax-items")
@require_login
def list_items(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """List the tax items of one document the caller may see."""
    record = _file(request, db, file_id, FILE_SHARE_ROLE_VIEWER)
    items = db.query(TaxItem).filter(TaxItem.file_id == file_id).order_by(TaxItem.tax_year.desc(), TaxItem.id).all()
    return {
        "items": [tax_item_for_token(request, record, item_to_dict(i)) for i in items],
        "categories": list(categories()),
    }


@router.post("/files/{file_id}/tax-items", status_code=201)
@require_login
def create_item(request: Request, file_id: int, body: TaxItemBody, db: DbSession) -> dict[str, Any]:
    """Mark a document as tax relevant by hand.  Works with AI switched off; the item is confirmed at once.

    With an API token (an agent) the item is only ``suggested`` and keeps ``source=agent`` until the user
    confirms it in the browser (#1581).
    """
    return add_item(request, file_id, body, db)


def add_item(request: Request, file_id: int, body: TaxItemBody, db: Session) -> dict[str, Any]:
    """Store a new tax item; see :func:`create_item`. Also used by the MCP server."""
    record = _file(request, db, file_id, FILE_SHARE_ROLE_EDITOR)
    category = normalize_category(body.category)
    if category is None:
        raise HTTPException(status_code=422, detail="Unknown category")
    agent = _by_token(request)
    if agent and body.status == "confirmed":
        raise HTTPException(status_code=403, detail="Only the user can confirm a tax item")
    year = body.tax_year or dt.date.today().year - 1
    item = TaxItem(
        file_id=record.id,
        owner_id=record.owner_id,
        tax_year=year,
        person_owner_id=body.person_owner_id or record.owner_id,
        category=category,
        source="agent" if agent else "user",
        status="suggested" if agent else "confirmed",
        share_percent=100,
    )
    extras = {key: value for key, value in body.model_dump(exclude_unset=True).items() if key in EXTRA_FIELDS}
    _clean_extras(extras)
    for key, value in extras.items():
        setattr(item, key, value)
    if category != "travel":
        item.travel_kind = None
    before = property_memberships(db, int(record.id))
    db.add(item)
    db.commit()
    queue_sidecar_refresh(int(record.id), db)
    queue_property_index(record.owner_id, before ^ property_memberships(db, int(record.id)))
    if not agent:
        queue_after_confirm(db, int(record.id))  # receipt inbox by mail (#1649)
    return item_to_dict(item)


@router.patch("/tax-items/{item_id}")
@require_login
def update_item(request: Request, item_id: int, body: TaxItemBody, db: DbSession) -> dict[str, Any]:
    """Confirm, reject or change an item.  A changed item belongs to the user and is not replaced by the AI."""
    return change_item(request, item_id, body, db)


def change_item(request: Request, item_id: int, body: TaxItemBody, db: Session) -> dict[str, Any]:
    """Change a tax item; see :func:`update_item`. Also used by the MCP server."""
    item = _item(request, db, item_id)
    was_confirmed = item.status == "confirmed"
    if _by_token(request):
        # An agent may suggest and refine, never confirm or overrule the user (#1581).
        if body.status == "confirmed":
            raise HTTPException(status_code=403, detail="Only the user can confirm a tax item")
        if item.status != "suggested" or item.source == "user":
            raise HTTPException(status_code=409, detail="The user has decided on this item")
        before = property_memberships(db, int(item.file_id))
        _apply(item, body, db)
        item.source = "agent"
        db.commit()
        queue_sidecar_refresh(int(item.file_id), db)
        _refresh_property_years(db, int(item.file_id), before)
        return item_to_dict(item)
    before = property_memberships(db, int(item.file_id))
    _apply(item, body, db)
    item.source = "user"
    db.commit()
    queue_sidecar_refresh(int(item.file_id), db)
    _refresh_property_years(db, int(item.file_id), before)
    if item.status == "confirmed" and not was_confirmed:
        queue_after_confirm(db, int(item.file_id))  # receipt inbox by mail (#1649)
    after_answers(db, [item])
    return item_to_dict(item)


class Answer(BaseModel):
    """The group an entry belongs to, or no group for a letter that stays out of the tax return."""

    model_config = ConfigDict(extra="forbid")

    id: int
    category: str | None = Field(max_length=32)


class AnswersBody(BaseModel):
    """Answers to several open suggestions."""

    model_config = ConfigDict(extra="forbid")

    answers: list[Answer] = Field(min_length=1, max_length=MAX_ANSWERS)


@router.post("/tax-items/answers")
@require_login
def answer_items(request: Request, body: AnswersBody, db: DbSession) -> dict[str, list[int]]:
    """Confirm or reject several suggestions at once, each with the group the person saw.

    Entries that were answered or replaced meanwhile are left alone; ``answered`` names the ones that were stored.
    """
    get_current_owner_id(request)  # recognises a token also where sign-in is switched off
    if _by_token(request):
        raise HTTPException(status_code=403, detail="Only the user can confirm a tax item")
    wanted = {one.id: one.category for one in body.answers}
    for category in wanted.values():
        if category is not None and normalize_category(category) is None:
            raise HTTPException(status_code=422, detail="Unknown category")
    items: list[TaxItem] = []
    before: dict[int, set[tuple[str, int]]] = {}
    for item in db.query(TaxItem).filter(TaxItem.id.in_(wanted)).order_by(TaxItem.id).all():
        _file(request, db, int(item.file_id), FILE_SHARE_ROLE_EDITOR)
        if item.status == "suggested":
            before.setdefault(int(item.file_id), property_memberships(db, int(item.file_id)))
            items.append(item)
    for item in items:
        category = wanted[int(item.id)]
        _apply(item, TaxItemBody(status="confirmed", category=category) if category else TaxItemBody(status="rejected"))
        item.source = "user"
    db.commit()
    confirmed = {int(item.file_id) for item in items if item.status == "confirmed"}
    for file_id, memberships in before.items():
        queue_sidecar_refresh(file_id, db)
        _refresh_property_years(db, file_id, memberships)
        if file_id in confirmed:
            queue_after_confirm(db, file_id)  # receipt inbox by mail (#1649)
    after_answers(db, items)
    return {"answered": [int(item.id) for item in items]}


@router.delete("/tax-items/{item_id}", status_code=204)
@require_login
def delete_item(request: Request, item_id: int, db: DbSession) -> None:
    """Remove an item.  Rejecting keeps a marker that stops the AI from suggesting it again; delete does not."""
    item = _item(request, db, item_id)
    file_id = int(item.file_id)
    before = property_memberships(db, file_id)
    db.delete(item)
    db.commit()
    queue_sidecar_refresh(file_id, db)
    _refresh_property_years(db, file_id, before)


class OwnInvoicesBody(BaseModel):
    """``apply`` false (the default) only reports."""

    model_config = ConfigDict(extra="forbid")

    apply: bool = False


@router.post("/tax-items/own-invoices")
@require_login
def correct_own_invoices(request: Request, body: OwnInvoicesBody, db: DbSession) -> dict[str, Any]:
    """Count (dry run) or correct open AI suggestions that call an invoice the user wrote a cost.

    Only the caller's own documents; confirmed, rejected and hand-made entries stay as they are. No AI is used.
    """
    if _by_token(request) and body.apply:
        raise HTTPException(status_code=403, detail="Only the user can change these entries together")
    query = own_files(
        db.query(TaxItem, FileRecord).join(FileRecord, TaxItem.file_id == FileRecord.id),
        request,
        get_current_owner_id(request),
    ).filter(TaxItem.source == "ai", TaxItem.status == "suggested")
    ids = correct_suggestions(db, [(item, record) for item, record in query.all()], body.apply)
    if body.apply:
        for file_id in ids:
            queue_sidecar_refresh(file_id, db)
    return {"dry_run": not body.apply, "documents": len(ids), "file_ids": ids}


@router.get("/tax-items")
@require_login
def list_own_items(
    request: Request,
    db: DbSession,
    year: int | None = Query(default=None, ge=MIN_YEAR, le=MAX_YEAR),
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """List the tax items of the caller's own documents (basis of the tax filter and the tax folder)."""
    if status is not None and status not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    query = own_files(
        db.query(TaxItem, FileRecord).join(FileRecord, TaxItem.file_id == FileRecord.id),
        request,
        get_current_owner_id(request),
    )
    if year is not None:
        query = query.filter(TaxItem.tax_year == year)
    if status is not None:
        query = query.filter(TaxItem.status == status)
    total = query.count()
    rows = query.order_by(TaxItem.tax_year.desc(), TaxItem.category, TaxItem.id).limit(limit).offset(offset).all()
    items = [
        {
            **tax_item_for_token(request, rec, item_to_dict(item)),
            "document": {"id": rec.id, "title": rec.document_title or rec.original_filename},
        }
        for item, rec in rows
    ]
    return {"total": total, "items": items}

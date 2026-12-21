"""Tax relevance of documents (#1529): read, mark, confirm, change and remove tax items."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, FILE_SHARE_ROLE_VIEWER, FileRecord, TaxItem
from app.tasks.agent_sidecar import queue_sidecar_refresh
from app.utils.receipt_inbox import queue_after_confirm
from app.utils.start_page import own_files
from app.utils.tax_categories import MAX_YEAR, MIN_YEAR, categories, normalize_category
from app.utils.tax_items import STATUSES, item_to_dict
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role

router = APIRouter(tags=["tax"])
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


def _apply(item: TaxItem, body: TaxItemBody) -> None:
    data = body.model_dump(exclude_unset=True)
    if "category" in data:
        category = normalize_category(data["category"])
        if category is None or category not in categories():
            raise HTTPException(status_code=422, detail="Unknown category")
        data["category"] = category
    if "status" in data and data["status"] not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    if data.get("tax_year") is None:
        data.pop("tax_year", None)
    if data.get("category") is None:
        data.pop("category", None)
    for key, value in data.items():
        setattr(item, key, value)


@router.get("/files/{file_id}/tax-items")
@require_login
def list_items(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """List the tax items of one document the caller may see."""
    _file(request, db, file_id, FILE_SHARE_ROLE_VIEWER)
    items = db.query(TaxItem).filter(TaxItem.file_id == file_id).order_by(TaxItem.tax_year.desc(), TaxItem.id).all()
    return {"items": [item_to_dict(i) for i in items], "categories": list(categories())}


@router.post("/files/{file_id}/tax-items", status_code=201)
@require_login
def create_item(request: Request, file_id: int, body: TaxItemBody, db: DbSession) -> dict[str, Any]:
    """Mark a document as tax relevant by hand.  Works with AI switched off; the item is confirmed at once."""
    record = _file(request, db, file_id, FILE_SHARE_ROLE_EDITOR)
    category = normalize_category(body.category)
    if category is None:
        raise HTTPException(status_code=422, detail="Unknown category")
    year = body.tax_year or dt.date.today().year - 1
    item = TaxItem(
        file_id=record.id,
        owner_id=record.owner_id,
        tax_year=year,
        person_owner_id=body.person_owner_id or record.owner_id,
        category=category,
        amount_cents=body.amount_cents,
        note=body.note,
        source="user",
        status="confirmed",
    )
    db.add(item)
    db.commit()
    queue_sidecar_refresh(int(record.id), db)
    queue_after_confirm(db, int(record.id))  # receipt inbox by mail (#1649)
    return item_to_dict(item)


@router.patch("/tax-items/{item_id}")
@require_login
def update_item(request: Request, item_id: int, body: TaxItemBody, db: DbSession) -> dict[str, Any]:
    """Confirm, reject or change an item.  A changed item belongs to the user and is not replaced by the AI."""
    item = _item(request, db, item_id)
    was_confirmed = item.status == "confirmed"
    _apply(item, body)
    item.source = "user"
    db.commit()
    queue_sidecar_refresh(int(item.file_id), db)
    if item.status == "confirmed" and not was_confirmed:
        queue_after_confirm(db, int(item.file_id))  # receipt inbox by mail (#1649)
    return item_to_dict(item)


@router.delete("/tax-items/{item_id}", status_code=204)
@require_login
def delete_item(request: Request, item_id: int, db: DbSession) -> None:
    """Remove an item.  Rejecting keeps a marker that stops the AI from suggesting it again; delete does not."""
    item = _item(request, db, item_id)
    file_id = int(item.file_id)
    db.delete(item)
    db.commit()
    queue_sidecar_refresh(file_id, db)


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
        {**item_to_dict(item), "document": {"id": rec.id, "title": rec.document_title or rec.original_filename}}
        for item, rec in rows
    ]
    return {"total": total, "items": items}

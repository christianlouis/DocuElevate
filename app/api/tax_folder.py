"""The tax folder per year and person, bulk confirm, and the export for the tax adviser (#1530)."""

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, TaxExport, TaxItem
from app.services.missing_documents import tax_hints
from app.tasks.tax_export import build_tax_export
from app.utils.receipt_inbox import queue_after_confirm
from app.utils.tax_folder import (
    EXPORT_LIFETIME,
    HOUSEHOLD,
    create_export,
    datev_receipts,
    download_name,
    folder_for,
    person_key,
    persons_of,
    share_export,
    visible_rows,
    years_of,
)
from app.utils.tax_learning import settle
from app.utils.tax_places import names_by_key
from app.utils.tax_review import after_answers, is_running
from app.utils.user_scope import get_current_owner_id, has_file_role

router = APIRouter(prefix="/tax-folder", tags=["tax"])
DbSession = Annotated[Session, Depends(get_db)]


class BulkBody(BaseModel):
    """Confirm every suggested item of a year and person, optionally of one category."""

    model_config = ConfigDict(extra="forbid")
    year: int = Field(ge=1990, le=2100)
    person: str = Field(max_length=255)
    category: str | None = Field(default=None, max_length=32)


class ExportBody(BaseModel):
    """What to export."""

    model_config = ConfigDict(extra="forbid")
    year: int = Field(ge=1990, le=2100)
    person: str = Field(max_length=255)
    include_unchecked: bool = False
    format: Literal["folder", "datev"] = "folder"
    month: int | None = Field(default=None, ge=1, le=12)


class ShareBody(BaseModel):
    """How long the tax adviser may download."""

    model_config = ConfigDict(extra="forbid")
    hours: int = Field(default=24, ge=1, le=24)


def _me(request: Request) -> str:
    return get_current_owner_id(request) or "default"


def _export(request: Request, db: Session, export_id: int) -> TaxExport:
    export = db.get(TaxExport, export_id)
    if export is None or export.owner_id != _me(request):
        raise HTTPException(status_code=404, detail="Export not found")
    return export


def _export_state(export: TaxExport) -> dict[str, Any]:
    return {
        "id": export.id,
        "status": export.status,
        "item_count": export.item_count,
        "format": export.export_format or "folder",
        "month": export.month,
        "expires_at": export.expires_at.isoformat() if export.expires_at else None,
    }


@router.get("")
@require_login
def get_folder(
    request: Request,
    db: DbSession,
    year: int | None = Query(default=None, ge=1990, le=2100),
    person: str | None = Query(default=None, max_length=255),
    purpose: str | None = Query(default=None, pattern="^(private|employee|business|rental)$"),
) -> dict[str, Any]:
    """Years, person tabs, the to-check list, categories with sums and hints for one year and person.

    *purpose* filters the items by what they are for (#1581); sums count each item's share.
    """
    me = _me(request)
    rows = visible_rows(db, me, request)
    years = years_of(rows)
    year = year or (years[0] if years else dt.date.today().year - 1)
    persons = persons_of(rows, me)
    keys = [p["key"] for p in persons]
    person = person if person in keys else (keys[0] if keys else person_key(me))
    names = names_by_key(db, keys)
    persons = [{**one, **names.get(one["key"], {"association": False})} for one in persons]
    data = folder_for(rows, year, person, purpose=purpose)
    data.update({"years": years, "persons": persons, "hints": tax_hints(db, me, rows, year, person), "me": me})
    return data


@router.post("/bulk-confirm")
@require_login
def bulk_confirm(request: Request, body: BulkBody, db: DbSession) -> dict[str, int]:
    """Confirm the suggested items of a year and person in one click.  Only documents you may edit change."""
    me = _me(request)
    answers: list[TaxItem] = []
    confirmed_files: set[int] = set()
    for item, record in visible_rows(db, me, request, years=(body.year,)):
        if item.status != "suggested" or person_key(item.person_owner_id) != body.person:
            continue
        if body.category and item.category != body.category:
            continue
        if item.advice_out:  # suggested to stay out of the tax return: this needs an answer of its own
            continue
        if not has_file_role(record, me, db, minimum_role=FILE_SHARE_ROLE_EDITOR):
            continue
        item.status = "confirmed"
        item.source = "user"
        settle(item)
        answers.append(item)
        confirmed_files.add(int(record.id))
    db.commit()
    changed = len(answers)
    after_answers(db, answers)
    for file_id in sorted(confirmed_files):
        queue_after_confirm(db, file_id)  # receipt inbox by mail (#1649)
    return {"confirmed": changed}


@router.get("/review")
@require_login
def review_state(
    request: Request,
    db: DbSession,
    year: Annotated[int, Query(ge=1990, le=2100)],
    person: Annotated[str, Query(max_length=255)],
) -> dict[str, bool]:
    """Tell whether the AI is looking at the caller's open suggestions of this year and person right now."""
    return {"running": is_running(db, get_current_owner_id(request), None if person == HOUSEHOLD else person, year)}


@router.post("/exports", status_code=202)
@require_login
def start_export(request: Request, body: ExportBody, db: DbSession) -> dict[str, Any]:
    """Queue the ZIP for a year and person.  The ZIP is kept for 24 hours."""
    me = _me(request)
    rows = visible_rows(db, me, request, years=(body.year,))
    if body.person not in {person_key(i.person_owner_id) for i, _ in rows}:
        raise HTTPException(status_code=404, detail="No items for this person")
    if body.format == "datev":
        receipts = datev_receipts(db, me, body.year, body.person, body.month, request)
        if not any(r.exportable for r in receipts):
            raise HTTPException(status_code=409, detail="No confirmed business receipts to export")
    export = create_export(
        db, me, body.year, body.person, body.include_unchecked, export_format=body.format, month=body.month
    )
    build_tax_export.delay(export.id)
    return _export_state(export)


@router.get("/datev-preview")
@require_login
def datev_preview(
    request: Request,
    db: DbSession,
    year: Annotated[int, Query(ge=1990, le=2100)],
    person: Annotated[str, Query(max_length=255)],
    month: Annotated[int | None, Query(ge=1, le=12)] = None,
) -> dict[str, Any]:
    """Dry run of the DATEV export (#1622): which business receipts would go in, and which are left out and why."""
    from app.utils.datev_export import preview

    receipts = datev_receipts(db, _me(request), year, person, month, request)
    return {"year": year, "month": month, "person": person, **preview(receipts)}


@router.get("/exports/{export_id}")
@require_login
def export_status(request: Request, export_id: int, db: DbSession) -> dict[str, Any]:
    """Tell whether the ZIP is ready."""
    return _export_state(_export(request, db, export_id))


@router.get("/exports/{export_id}/download")
@require_login
def export_download(request: Request, export_id: int, db: DbSession) -> FileResponse:
    """Download the ZIP as its owner."""
    export = _export(request, db, export_id)
    if export.status != "ready" or not export.file_path:
        raise HTTPException(status_code=409, detail="The export is not ready")
    return FileResponse(export.file_path, media_type="application/zip", filename=download_name(export))


@router.post("/exports/{export_id}/share")
@require_login
def export_share(request: Request, export_id: int, body: ShareBody, db: DbSession) -> dict[str, Any]:
    """Create a download link without login for the tax adviser.  It dies with the file, within 24 hours."""
    export = _export(request, db, export_id)
    if export.status != "ready":
        raise HTTPException(status_code=409, detail="The export is not ready")
    token = share_export(db, export, body.hours)
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return {
        "url": f"{base}/tax-export/{token}",
        "valid_hours": min(body.hours, int(EXPORT_LIFETIME.total_seconds() // 3600)),
    }

"""Year binder to print (#1619): preview, queue the PDF, status and download."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import require_login
from app.database import get_db
from app.models import BinderExport, FileRecord, UserProfile
from app.utils import binder
from app.utils.i18n import DEFAULT_LANGUAGE, detect_language, get_language_info, translate
from app.utils.start_page import own_files
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/binders", tags=["Binders"])
DbSession = Annotated[Session, Depends(get_db)]

YEAR = Field(ge=1990, le=2100)


class BinderBody(BaseModel):
    """What to print."""

    model_config = ConfigDict(extra="forbid")
    year: int = YEAR
    scope: str = Field(default=binder.SCOPE_ALL, max_length=40)
    order: str = Field(default="oldest", pattern="^(oldest|newest)$")
    exclude: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=200)


def _me(request: Request) -> str:
    return get_current_owner_id(request) or "default"


def _locale(request: Request) -> str:
    language = get_language_info(detect_language(request))
    return language["code"] if language else DEFAULT_LANGUAGE


def _owner_label(db: Session, owner: str) -> str:
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner).first()
    name = getattr(profile, "display_name", None) if profile else None
    return str(name or "")


def _rows(request: Request, db: Session, year: int) -> list[Any]:
    query = own_files(db.query(FileRecord), request, get_current_owner_id(request))
    return binder.candidates(db, query, year)


def _plan(request: Request, db: Session, body: BinderBody) -> tuple[dict[str, Any], list[dict[str, str]]]:
    locale = _locale(request)
    rows = _rows(request, db, body.year)
    scopes = binder.scopes_of(rows, locale)
    if body.scope not in {s["key"] for s in scopes}:
        raise HTTPException(status_code=404, detail="No documents for this scope")
    sections = binder.build_sections(rows, body.year, body.scope, locale, body.order, set(body.exclude))
    plan = binder.plan_of(sections)
    scope_label = next(s["label"] for s in scopes if s["key"] == body.scope)
    plan["title"] = translate("binder.title", locale) if body.scope == binder.SCOPE_ALL else scope_label
    plan["owner"] = _owner_label(db, _me(request))
    return plan, scopes


def _state(export: BinderExport) -> dict[str, Any]:
    return {
        "id": export.id,
        "status": export.status,
        "page_count": export.page_count,
        "document_count": export.document_count,
        "expires_at": export.expires_at.isoformat() if export.expires_at else None,
    }


def _export(request: Request, db: Session, export_id: int) -> BinderExport:
    export = db.get(BinderExport, export_id)
    if export is None or export.owner_id != _me(request) or binder.is_expired(export):
        raise HTTPException(status_code=404, detail="Binder not found")
    return export


@router.get("/preview")
@require_login
async def preview(
    request: Request,
    db: DbSession,
    year: Annotated[int, Query(ge=1990, le=2100)] = dt.date.today().year - 1,
    scope: Annotated[str, Query(max_length=40)] = binder.SCOPE_ALL,
    order: Annotated[str, Query(pattern="^(oldest|newest)$")] = "oldest",
    exclude: Annotated[list[Annotated[str, Field(max_length=40)]] | None, Query(max_length=200)] = None,
) -> dict[str, Any]:
    """Sections, page count and binder width for a year and scope.  Nothing is generated yet."""
    body = BinderBody(year=year, scope=scope, order=order, exclude=list(exclude or []))
    try:
        plan, scopes = await run_in_threadpool(_plan, request, db, body)
    except HTTPException:
        locale = _locale(request)
        rows = await run_in_threadpool(_rows, request, db, year)
        return {"year": year, "scopes": binder.scopes_of(rows, locale), "sections": [], "page_count": 0,
                "width_mm": 0, "document_count": 0}  # fmt: skip
    if body.exclude:
        # Show deselected sections too, so they can be ticked again.
        full = BinderBody(year=year, scope=scope, order=order)
        full_plan, _ = await run_in_threadpool(_plan, request, db, full)
        chosen = {s["key"] for s in plan["sections"]}
        plan["all_sections"] = [
            {"key": s["key"], "title": s["title"], "pages": s["pages"], "documents": len(s["documents"]),
             "selected": s["key"] in chosen}
            for s in full_plan["sections"]
        ]  # fmt: skip
    else:
        plan["all_sections"] = [
            {"key": s["key"], "title": s["title"], "pages": s["pages"], "documents": len(s["documents"]),
             "selected": True}
            for s in plan["sections"]
        ]  # fmt: skip
    plan.update({"year": year, "scopes": scopes})
    plan.pop("owner", None)
    return plan


@router.post("", status_code=202)
@require_login
async def start(request: Request, body: BinderBody, db: DbSession) -> dict[str, Any]:
    """Queue the binder PDF.  It can be downloaded for 24 hours."""
    from app.tasks.binder_export import build_binder

    plan, _scopes = await run_in_threadpool(_plan, request, db, body)
    if not plan["sections"]:
        raise HTTPException(status_code=409, detail="Nothing to print")
    export = binder.create_export(db, _me(request), body.year, body.scope, body.order, _locale(request), plan)
    build_binder.delay(export.id)
    return _state(export)


@router.get("/{export_id}")
@require_login
def status(request: Request, export_id: int, db: DbSession) -> dict[str, Any]:
    """Tell whether the PDF is ready."""
    return _state(_export(request, db, export_id))


@router.get("/{export_id}/download")
@require_login
def download(request: Request, export_id: int, db: DbSession) -> FileResponse:
    """Download the PDF as its owner."""
    export = _export(request, db, export_id)
    if export.status != "ready" or not export.file_path:
        raise HTTPException(status_code=409, detail="The binder is not ready")
    return FileResponse(
        export.file_path,
        media_type="application/pdf",
        filename=f"Jahresordner-{export.year}.pdf",
        headers={"Cache-Control": "private, no-store"},
    )

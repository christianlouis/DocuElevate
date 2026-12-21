"""Property year file (#1621): the checkable list of one property and year, its index and the expected list."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.utils import property_year as py
from app.utils.i18n import DEFAULT_LANGUAGE, detect_language, get_language_info
from app.utils.start_page import own_files
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/properties", tags=["Properties"])
DbSession = Annotated[Session, Depends(get_db)]
Code = Annotated[str, Path(pattern="^[0-9a-f]{6}$")]
Year = Annotated[int, Path(ge=1990, le=2100)]


class NotApplicableBody(BaseModel):
    """Expected documents that do not apply this year."""

    model_config = ConfigDict(extra="forbid")
    keys: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=30)


class ExpectedBody(BaseModel):
    """The person's own list of expected documents; an empty list restores the default."""

    model_config = ConfigDict(extra="forbid")
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=30)


def _me(request: Request) -> str:
    return get_current_owner_id(request) or "default"


def _locale(request: Request) -> str:
    language = get_language_info(detect_language(request))
    return language["code"] if language else DEFAULT_LANGUAGE


def _property(request: Request, db: Session, code: str) -> dict[str, str]:
    """The caller's own property with this code; 404 for anyone else's."""
    prop = py.property_by_code(db, _me(request), code)
    if prop is None:
        raise HTTPException(status_code=404, detail="Property not found")
    return prop


def _report(request: Request, db: Session, code: str, year: int) -> py.Report:
    prop = _property(request, db, code)
    query = own_files(db.query(FileRecord), request, get_current_owner_id(request))
    return py.build_report(db, query, _me(request), prop, year, _locale(request))


@router.get("")
@require_login
def list_properties(request: Request, db: DbSession) -> dict[str, Any]:
    """The caller's properties from the context profile, with the code used in the other routes."""
    return {"properties": py.properties_of(db, _me(request))}


@router.get("/{code}/years/{year}")
@require_login
async def property_year(request: Request, code: Code, year: Year, db: DbSession) -> dict[str, Any]:
    """Every document of the property and year once, grouped, and what is expected but missing."""
    report = await run_in_threadpool(_report, request, db, code, year)
    return py.report_json(report)


@router.get("/{code}/years/{year}/index.md", response_class=PlainTextResponse)
@require_login
async def property_year_index(request: Request, code: Code, year: Year, db: DbSession) -> PlainTextResponse:
    """The same as Markdown with a YAML header (format version in ``version``)."""
    report = await run_in_threadpool(_report, request, db, code, year)
    return PlainTextResponse(
        py.render_index(report, _locale(request)),
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "private, no-store"},
    )


@router.put("/{code}/years/{year}/not-applicable")
@require_login
def set_not_applicable(
    request: Request, code: Code, year: Year, body: NotApplicableBody, db: DbSession
) -> dict[str, Any]:
    """Mark expected documents as "not applicable" this year (replaces the marks of the year)."""
    from app.tasks.agent_sidecar import queue_property_index

    prop = _property(request, db, code)
    try:
        keys = py.save_not_applicable(db, _me(request), code, year, body.keys)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    queue_property_index(_me(request), {(prop["name"], year)})
    return {"not_applicable": keys}


@router.get("/{code}/expected")
@require_login
def get_expected(request: Request, code: Code, db: DbSession) -> dict[str, Any]:
    """The expected documents per year that apply to this property."""
    _property(request, db, code)
    return {"items": py.expected_for(db, _me(request), code), "default": py.DEFAULT_EXPECTED}


@router.put("/{code}/expected")
@require_login
def set_expected(request: Request, code: Code, body: ExpectedBody, db: DbSession) -> dict[str, Any]:
    """Store the person's own list; an empty list goes back to the default."""
    _property(request, db, code)
    try:
        items = py.save_expected(db, _me(request), code, body.items)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"items": items}

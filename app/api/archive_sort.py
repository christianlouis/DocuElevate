"""Sort an imported archive as copies (#1610): sources, preview, dry run CSV, start a run, run status."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.utils import archive_sort as sort
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/archive-sort", tags=["Archive sort"])
DbSession = Annotated[Session, Depends(get_db)]
Days = Annotated[int | None, Query(ge=1, le=36500)]


class RunBody(BaseModel):
    """Start copying: the same source and slice as the dry run the person looked at."""

    model_config = ConfigDict(extra="forbid")
    integration_id: int
    days: int | None = Field(default=None, ge=1, le=36500)
    expected_total: int = Field(ge=0, description="Number of files in the dry run; must still match.")


def _me(request: Request) -> str:
    return get_current_owner_id(request) or "default"


def _entries(request: Request, db: Session, integration_id: int, days: int | None) -> list[sort.Entry]:
    me = _me(request)
    if sort.integration_of(db, me, integration_id) is None:
        raise HTTPException(status_code=404, detail="Archive not found")
    return sort.entries(db, me, integration_id, days=days, locale=sort.owner_locale(me))


@router.get("/sources")
@require_login
def sources(request: Request, db: DbSession) -> dict[str, Any]:
    """The person's imported Dropbox archives, and whether copying is switched on."""
    return {"sources": sort.dropbox_sources(db, _me(request)), "enabled": bool(settings.archive_sort_enabled)}


@router.get("/preview")
@require_login
def preview(request: Request, db: DbSession, integration_id: int, days: Days = None) -> dict[str, Any]:
    """Read-only: the folder tree with counts and examples, and samples with their reason."""
    return {
        "integration_id": integration_id,
        "days": days,
        **sort.proposal(_entries(request, db, integration_id, days)),
    }


@router.get("/plan.csv")
@require_login
def plan_csv(request: Request, db: DbSession, integration_id: int, days: Days = None) -> Response:
    """The dry run: every file once, source path and target path."""
    rows = sort.plan_rows(_entries(request, db, integration_id, days))
    return Response(
        content="\ufeff" + sort.plan_csv(rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="archive-sort-plan.csv"', "Cache-Control": "no-store"},
    )


@router.post("/runs")
@require_login
def start(request: Request, body: RunBody, db: DbSession) -> dict[str, Any]:
    """Store the plan and start copying.  Needs the ``archive_sort_enabled`` switch; never moves an original."""
    if not settings.archive_sort_enabled:
        raise HTTPException(status_code=403, detail="Sorting as copies is switched off")
    rows = sort.plan_rows(_entries(request, db, body.integration_id, body.days))
    if not rows:
        raise HTTPException(status_code=409, detail="Nothing to copy")
    if len(rows) != body.expected_total:
        raise HTTPException(status_code=409, detail="The archive changed since the dry run; check it again")
    run = sort.start_run(db, _me(request), body.integration_id, rows, body.days)
    from app.tasks.archive_sort import run_archive_sort

    run_archive_sort.delay(run.id)
    return sort.run_state(db, run)


@router.get("/runs/{run_id}")
@require_login
def run_status(request: Request, run_id: int, db: DbSession) -> dict[str, Any]:
    """Status of one of the person's runs."""
    run = sort.run_of(db, _me(request), run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return sort.run_state(db, run)

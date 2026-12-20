"""Admin API for the backfill of the short document description.

POST /api/admin/summary-backfill          – queue documents of the last N days (throttled)
POST /api/admin/summary-backfill/compare  – describe stored samples again with another level, store nothing
GET  /api/admin/summary-backfill/progress – how many documents of the last N days still lack a description
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import FileRecord
from app.tasks.summary_backfill import candidate_ids, start_summary_backfill
from app.utils.ai_quality import levels
from app.utils.summary_ai import generate_summary, has_summary

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/summary-backfill", tags=["admin-summary-backfill"])


def _require_admin(request: Request) -> dict:
    from app.auth import require_admin as _central_require_admin

    return _central_require_admin(request)


AdminUser = Annotated[dict, Depends(_require_admin)]
DbSession = Annotated[Session, Depends(get_db)]


class StartRequest(BaseModel):
    """Which documents to describe and with which quality level."""

    days: int | None = Field(90, ge=1, le=36500, description="Only documents of the last N days; null = all")
    limit: int = Field(500, ge=1, le=20000)
    level: str = "standard"
    fix_language: bool = Field(False, description="Also rewrite descriptions in the wrong language (de/en)")


class CompareRequest(BaseModel):
    """Re-describe documents that already have a description with another level. Stores nothing."""

    file_ids: list[int] = Field(min_length=1, max_length=20)
    level: str = "standard"
    model: str | None = Field(
        None, max_length=100, description="Instance gateway model to compare with; stores nothing"
    )


def _check_level(level: str) -> None:
    if level not in levels():
        raise HTTPException(status_code=422, detail=f"Unknown quality level. Available: {', '.join(levels())}")


@router.post("")
def start(body: StartRequest, _admin: AdminUser) -> dict:
    """Queue the backfill. The quality level is chosen here and never raised automatically."""
    _check_level(body.level)
    task = start_summary_backfill.delay(
        days=body.days, limit=body.limit, level=body.level, fix_language=body.fix_language
    )
    return {"task_id": task.id, "days": body.days, "limit": body.limit, "level": body.level}


@router.get("/progress")
def progress(
    _admin: AdminUser,
    db: DbSession,
    days: int | None = Query(90, ge=1, le=36500),
    fix_language: bool = False,
) -> dict:
    """Count documents of the window that still lack a description (AI allowed, with text)."""
    return {"days": days, "missing": len(candidate_ids(db, days, 100000, fix_language))}


@router.post("/compare")
def compare(body: CompareRequest, _admin: AdminUser, db: DbSession) -> dict:
    """Return stored and freshly generated descriptions side by side. The result contains document content."""
    _check_level(body.level)
    items = []
    for record in db.query(FileRecord).filter(FileRecord.id.in_(body.file_ids)).all():
        if not has_summary(record):
            continue
        import json

        stored = json.loads(record.ai_metadata or "{}")
        fresh = generate_summary(record, body.level, body.model)
        items.append(
            {
                "id": record.id,
                "title": stored.get("title") or stored.get("filename"),
                "stored": stored.get("summary"),
                "stored_model": stored.get("summary_model"),
                "compare": fresh[0] if fresh else None,
                "compare_model": fresh[1] if fresh else None,
            }
        )
    return {"level": body.level, "items": items}

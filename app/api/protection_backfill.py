"""Admin API for classifying documents from before protection levels existed (#1577).

POST /api/admin/protection-backfill          – count the documents of the last N days; ``apply`` starts the run
POST /api/admin/protection-backfill/compare  – ask another model about classified documents, store nothing
GET  /api/admin/protection-backfill/progress – how many documents have which level
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import FileRecord
from app.tasks.protection_backfill import candidate_query, run_protection_backfill
from app.utils.ai_quality import levels
from app.utils.protection import LEVEL_E, SOURCE_MANUAL, derive_level, metadata_of
from app.utils.protection_ai import suggest_level

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/protection-backfill", tags=["admin-protection-backfill"])


def _require_admin(request: Request) -> dict:
    from app.auth import require_admin as _central_require_admin

    return _central_require_admin(request)


AdminUser = Annotated[dict, Depends(_require_admin)]
DbSession = Annotated[Session, Depends(get_db)]


class StartRequest(BaseModel):
    """Which documents to classify and with which quality level."""

    days: int | None = Field(90, ge=1, le=36500, description="Only documents of the last N days; null = all")
    limit: int = Field(500, ge=1, le=50000)
    level: str = "standard"
    apply: bool = Field(False, description="false only counts, true starts the run")


class CompareRequest(BaseModel):
    """Ask another level or model about a random sample of classified documents. Stores nothing."""

    days: int | None = Field(90, ge=1, le=36500)
    sample: int = Field(10, ge=1, le=20)
    level: str = "standard"
    model: str | None = Field(None, max_length=100, description="Instance gateway model to compare with")


def _check_level(level: str) -> None:
    if level not in levels():
        raise HTTPException(status_code=422, detail=f"Unknown quality level. Available: {', '.join(levels())}")


@router.post("")
def start(body: StartRequest, _admin: AdminUser, db: DbSession) -> dict:
    """Count, or start the run. The quality level is chosen here and never raised automatically."""
    _check_level(body.level)
    found = min(candidate_query(db, body.days).count(), body.limit)
    answer = {"documents": found, "days": body.days, "level": body.level, "started": False}
    if body.apply and found:
        task = run_protection_backfill.delay(days=body.days, limit=body.limit, level=body.level)
        answer |= {"started": True, "task_id": task.id}
    return answer


@router.get("/progress")
def progress(_admin: AdminUser, db: DbSession, days: int | None = Query(90, ge=1, le=36500)) -> dict:
    """Return the number of documents per level and how many still have none."""
    rows = (
        db.query(FileRecord.protection_level, func.count(FileRecord.id))
        .filter(FileRecord.is_duplicate.is_(False), FileRecord.deleted_at.is_(None))
        .group_by(FileRecord.protection_level)
        .all()
    )
    return {
        "days": days,
        "missing": candidate_query(db, days).count(),
        "all": {level or "none": count for level, count in rows},
    }


@router.post("/compare")
def compare(body: CompareRequest, _admin: AdminUser, db: DbSession) -> dict:
    """Return stored and freshly suggested levels side by side, without titles or contents."""
    _check_level(body.level)
    query = candidate_query(db, body.days, classified=True).filter(
        FileRecord.protection_level != LEVEL_E, FileRecord.protection_level_source != SOURCE_MANUAL
    )
    items = []
    for record in query.order_by(func.random()).limit(body.sample).all():
        fresh = suggest_level(record, body.level, body.model)
        items.append(
            {
                "id": record.id,
                "stored": record.protection_level,
                "rules": derive_level(metadata_of(record)),
                "compare": fresh[0] if fresh else None,
                "model": fresh[1] if fresh else None,
            }
        )
    return {"level": body.level, "items": items}

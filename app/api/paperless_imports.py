"""Start and follow imports of a Paperless-ngx archive (#1708)."""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import IntegrationType, PaperlessImportJob, UserIntegration
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/paperless-imports", tags=["Paperless import"])
DbSession = Annotated[Session, Depends(get_db)]


class PaperlessImportCreate(BaseModel):
    """What to import and how."""

    model_config = ConfigDict(extra="forbid")
    integration_id: int = Field(gt=0)
    mode: Literal["keep", "pipeline"] = "keep"
    dry_run: bool = True


def _owner(request: Request) -> str:
    owner = get_current_owner_id(request)
    if not owner or owner == "anonymous":
        raise HTTPException(status_code=401, detail="Sign in first")
    return str(owner)


def _response(job: PaperlessImportJob) -> dict[str, Any]:
    try:
        sample = json.loads(job.sample) if job.sample else []
    except ValueError:
        sample = []
    return {
        "id": job.id,
        "integration_id": job.integration_id,
        "mode": job.mode,
        "dry_run": job.dry_run,
        "state": job.state,
        "total": job.total,
        "imported": job.imported,
        "skipped": job.skipped,
        "failed": job.failed,
        "next_page": job.next_page,
        "sample": sample,
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


def _own_job(db: Session, owner: str, job_id: str) -> PaperlessImportJob:
    job = db.query(PaperlessImportJob).filter_by(id=job_id, owner_id=owner).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Import not found")
    return job


def _queue(job_id: str) -> None:
    from app.tasks.paperless_import import run_paperless_import

    run_paperless_import.delay(job_id)


@router.get("/sources")
@require_login
def list_paperless_sources(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """The caller's Paperless connections that an import can read from."""
    owner = _owner(request)
    rows = (
        db.query(UserIntegration)
        .filter(UserIntegration.owner_id == owner, UserIntegration.integration_type == IntegrationType.PAPERLESS)
        .order_by(UserIntegration.id)
        .all()
    )
    return [{"id": row.id, "name": row.name} for row in rows]


@router.post("", status_code=202)
@require_login
def start_paperless_import(request: Request, body: PaperlessImportCreate, db: DbSession) -> dict[str, Any]:
    """Start a dry run (default) or a real import from one of the caller's Paperless connections."""
    owner = _owner(request)
    integration = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.id == body.integration_id,
            UserIntegration.owner_id == owner,
            UserIntegration.integration_type == IntegrationType.PAPERLESS,
        )
        .first()
    )
    if integration is None:
        raise HTTPException(status_code=404, detail="Paperless connection not found")
    running = (
        db.query(PaperlessImportJob.id)
        .filter(PaperlessImportJob.owner_id == owner, PaperlessImportJob.state.in_(("queued", "running")))
        .first()
    )
    if running is not None and not body.dry_run:
        raise HTTPException(status_code=409, detail="An import is already running")
    job = PaperlessImportJob(
        id=str(uuid.uuid4()),
        owner_id=owner,
        integration_id=integration.id,
        mode=body.mode,
        dry_run=body.dry_run,
        state="queued",
    )
    db.add(job)
    db.commit()
    _queue(job.id)
    return _response(job)


@router.get("")
@require_login
def list_paperless_imports(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """The caller's imports, newest first."""
    owner = _owner(request)
    jobs = (
        db.query(PaperlessImportJob)
        .filter_by(owner_id=owner)
        .order_by(PaperlessImportJob.created_at.desc())
        .limit(20)
        .all()
    )
    return [_response(job) for job in jobs]


@router.get("/{job_id}")
@require_login
def get_paperless_import(request: Request, job_id: str, db: DbSession) -> dict[str, Any]:
    """Progress of one import."""
    return _response(_own_job(db, _owner(request), job_id))


@router.post("/{job_id}/resume", status_code=202)
@require_login
def resume_paperless_import(request: Request, job_id: str, db: DbSession) -> dict[str, Any]:
    """Continue a failed or stopped import from the page where it ended."""
    job = _own_job(db, _owner(request), job_id)
    if job.dry_run or job.state == "done":
        raise HTTPException(status_code=409, detail="This import cannot be resumed")
    job.state, job.error = "queued", None
    db.commit()
    _queue(job.id)
    return _response(job)


@router.post("/{job_id}/cancel")
@require_login
def cancel_paperless_import(request: Request, job_id: str, db: DbSession) -> dict[str, Any]:
    """Stop an import after the current page. Documents already imported stay."""
    job = _own_job(db, _owner(request), job_id)
    if job.state in ("queued", "running"):
        job.state = "cancelled"
        db.commit()
    return _response(job)

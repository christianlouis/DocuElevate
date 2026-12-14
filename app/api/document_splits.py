"""Split proposals for multi-letter scans (#1355).

These endpoints only *propose* splits. Nothing here changes a file, a share or
a destination: the dry run and the per-file check write to
``document_split_proposals`` and nowhere else.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_admin, require_login
from app.database import get_db
from app.models import DocumentSplitProposal, FileRecord
from app.tasks.document_split import (
    DEFAULT_BATCH_SIZE,
    MAX_BATCH_SIZE,
    analyse_file,
    scan_split_candidates,
    store_proposal,
)
from app.utils.document_boundaries import DETECTOR_VERSION
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)

router = APIRouter()

DbSession = Annotated[Session, Depends(get_db)]


class SplitDryRunRequest(BaseModel):
    """Options for the corpus dry run."""

    after_id: int = Field(0, ge=0, description="Resume after this file id")
    batch_size: int = Field(DEFAULT_BATCH_SIZE, ge=1, le=MAX_BATCH_SIZE)
    owner_id: str | None = Field(None, description="Only analyse this owner's files")
    force: bool = Field(False, description="Recompute proposals already stored for this detector version")


def _serialise(row: DocumentSplitProposal, record: FileRecord | None = None) -> dict:
    proposal = None
    if row.parts:
        try:
            proposal = json.loads(row.parts)
        except (TypeError, ValueError):
            proposal = None
    data = {
        "file_id": row.file_id,
        "status": row.status,
        "page_count": row.page_count,
        "part_count": row.part_count,
        "confidence": row.confidence,
        "detector_version": row.detector_version,
        "detail": row.detail,
        "proposal": proposal,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if record is not None:
        data["filename"] = record.original_filename
    return data


@router.post("/admin/document-splits/dry-run", status_code=status.HTTP_202_ACCEPTED)
def start_split_dry_run(body: SplitDryRunRequest, _admin: Annotated[dict, Depends(require_admin)]) -> dict:
    """Queue the split dry run over stored PDFs. It changes no document."""
    task = scan_split_candidates.delay(
        after_id=body.after_id,
        batch_size=body.batch_size,
        owner_id=body.owner_id,
        force=body.force,
        chain=True,
    )
    logger.info("Split dry run queued: after_id=%s batch_size=%s", body.after_id, body.batch_size)
    return {"status": "queued", "task_id": task.id, "detector_version": DETECTOR_VERSION}


@router.get("/admin/document-splits/report")
def split_report(
    request: Request,
    db: DbSession,
    _admin: Annotated[dict, Depends(require_admin)],
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Summarise the dry run: counts per status and the files that would be split.

    Counts cover every analysed file. The file list goes through the owner
    filter, so other users' private documents are counted but not listed.
    """
    counts = {
        s: n
        for s, n in db.query(DocumentSplitProposal.status, func.count(DocumentSplitProposal.id))
        .group_by(DocumentSplitProposal.status)
        .all()
    }
    parts_total = (
        db.query(func.coalesce(func.sum(DocumentSplitProposal.part_count), 0))
        .filter(DocumentSplitProposal.status.in_(["proposed", "needs_review"]))
        .scalar()
    )
    last_file_id = db.query(func.max(DocumentSplitProposal.file_id)).scalar()

    query = db.query(DocumentSplitProposal, FileRecord).join(FileRecord, FileRecord.id == DocumentSplitProposal.file_id)
    query = apply_owner_filter(query, request)
    if status_filter:
        query = query.filter(DocumentSplitProposal.status == status_filter)
    else:
        query = query.filter(DocumentSplitProposal.status.in_(["proposed", "needs_review"]))
    total = query.count()
    rows = query.order_by(DocumentSplitProposal.file_id).offset(offset).limit(limit).all()
    return {
        "detector_version": DETECTOR_VERSION,
        "counts": counts,
        "files_to_split": counts.get("proposed", 0) + counts.get("needs_review", 0),
        "parts_total": int(parts_total or 0),
        "last_file_id": last_file_id,
        "total": total,
        "items": [_serialise(row, record) for row, record in rows],
    }


@router.get("/files/{file_id}/split-proposal")
@require_login
def get_split_proposal(request: Request, file_id: int, db: DbSession):
    """Return the stored split proposal for a file the user can see."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No split proposal yet")
    return _serialise(row, record)


@router.post("/files/{file_id}/split-proposal")
@require_login
async def analyse_split_proposal(request: Request, file_id: int, db: DbSession):
    """Analyse one file now and store its split proposal. The file is not changed."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    values = await run_in_threadpool(analyse_file, record)
    row = store_proposal(db, record.id, values)
    db.commit()
    db.refresh(row)
    return _serialise(row, record)

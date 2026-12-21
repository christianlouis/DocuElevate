"""Merge proposals for single-page scans (#1394).

A user scans their own recent single-page files for pages of one document. The dry run only reports; a stored
scan writes proposals and nothing else. Applying a proposal writes one new document from the source files and
leaves the sources as they are. Every endpoint works on the caller's own files only.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import DocumentMergeProposal, FileRecord
from app.services.document_merge import (
    DEFAULT_SCAN_LIMIT,
    MAX_SCAN_LIMIT,
    link_merged_file,
    proposal_file_ids,
    scan,
)
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)

router = APIRouter()

DbSession = Annotated[Session, Depends(get_db)]


class MergeScanRequest(BaseModel):
    """Options for a merge scan."""

    dry_run: bool = Field(True, description="Only report; store nothing")
    limit: int = Field(DEFAULT_SCAN_LIMIT, ge=1, le=MAX_SCAN_LIMIT, description="Most recent files to look at")


def _owner_filter(query, owner_id: str | None):
    if owner_id is None:
        return query.filter(DocumentMergeProposal.owner_id.is_(None))
    return query.filter(DocumentMergeProposal.owner_id == owner_id)


def _own_proposal(db: Session, request: Request, proposal_id: int) -> DocumentMergeProposal:
    owner_id = get_current_owner_id(request)
    row = _owner_filter(
        db.query(DocumentMergeProposal).filter(DocumentMergeProposal.id == proposal_id), owner_id
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No merge proposal with this id")
    return row


def _item(db: Session, row: DocumentMergeProposal) -> dict:
    ids = proposal_file_ids(row)
    records = {r.id: r for r in db.query(FileRecord).filter(FileRecord.id.in_(ids)).all()}
    try:
        reasons = json.loads(row.reasons or "[]")
    except ValueError:
        reasons = []
    return {
        "id": row.id,
        "status": row.status,
        "confidence": row.confidence,
        "reasons": reasons,
        "merged_file_id": row.merged_file_id,
        "files": [
            {
                "id": file_id,
                "filename": records[file_id].original_filename if file_id in records else None,
                "created_at": records[file_id].created_at.isoformat()
                if file_id in records and records[file_id].created_at
                else None,
                "missing": file_id not in records,
            }
            for file_id in ids
        ],
    }


@router.get("/document-merges")
@require_login
def list_merge_proposals(
    request: Request,
    db: DbSession,
    status_filter: Annotated[
        Literal["proposed", "applying", "applied", "rejected", "all"], Query(alias="status")
    ] = "proposed",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """List the caller's merge proposals, newest first."""
    owner_id = get_current_owner_id(request)
    query = _owner_filter(db.query(DocumentMergeProposal), owner_id)
    if status_filter != "all":
        query = query.filter(DocumentMergeProposal.status == status_filter)
    total = query.count()
    rows = query.order_by(DocumentMergeProposal.id.desc()).offset(offset).limit(limit).all()
    for row in rows:
        if row.status == "applied" and row.merged_file_id is None:
            link_merged_file(db, row)
    return {"total": total, "items": [_item(db, row) for row in rows]}


@router.post("/document-merges/scan")
@require_login
async def scan_merge_proposals(request: Request, body: MergeScanRequest, db: DbSession) -> dict:
    """Look through the caller's recent single-page files for pages of one document.

    With ``dry_run`` (the default) nothing is stored. Otherwise new proposals are stored. No document, share or
    destination changes either way.
    """
    owner_id = get_current_owner_id(request)
    result = await run_in_threadpool(scan, db, owner_id, dry_run=body.dry_run, limit=body.limit)
    return result


@router.post("/document-merges/{proposal_id}/apply", status_code=status.HTTP_202_ACCEPTED)
@require_login
def apply_merge_proposal(request: Request, proposal_id: int, db: DbSession) -> dict:
    """Merge the proposal's files into one new document. A second call does nothing."""
    from app.tasks.document_merge import apply_document_merge

    row = _own_proposal(db, request, proposal_id)
    if row.status in ("applying", "applied"):
        return {"status": row.status, "id": row.id}
    if row.status != "proposed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This proposal was rejected")
    # Only one request may move the proposal on, so the task is queued once.
    changed = (
        db.query(DocumentMergeProposal)
        .filter(DocumentMergeProposal.id == row.id, DocumentMergeProposal.status == "proposed")
        .update(
            {
                DocumentMergeProposal.status: "applying",
                DocumentMergeProposal.resolved_by: get_current_owner_id(request),
                DocumentMergeProposal.resolved_at: datetime.now(timezone.utc),
            },
            synchronize_session=False,
        )
    )
    db.commit()
    if changed:
        apply_document_merge.delay(row.id)
        logger.info("Merge proposal %s queued", row.id)
    return {"status": "applying", "id": row.id}


@router.post("/document-merges/{proposal_id}/reject")
@require_login
def reject_merge_proposal(request: Request, proposal_id: int, db: DbSession) -> dict:
    """Mark a proposal as wrong. Its files are not proposed together again."""
    row = _own_proposal(db, request, proposal_id)
    if row.status != "proposed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only open proposals can be rejected")
    row.status = "rejected"
    row.resolved_by = get_current_owner_id(request)
    row.resolved_at = datetime.now(timezone.utc)
    db.commit()
    return _item(db, row)

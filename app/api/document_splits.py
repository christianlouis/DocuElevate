"""Split proposals for multi-letter scans (#1355).

These endpoints only *propose* splits. Nothing here changes a file, a share or
a destination: the dry run and the per-file check write to
``document_split_proposals`` and nowhere else.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess  # noqa: S404 - fixed argument list, no shell
import tempfile
import threading
from datetime import datetime, timezone
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_admin, require_login
from app.config import settings
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, DocumentSplitProposal, FileRecord, TribeMembership
from app.tasks.document_split import (
    DEFAULT_BATCH_SIZE,
    MAX_BATCH_SIZE,
    analyse_file,
    queue_split_batch,
    source_pdf_path,
    store_proposal,
)
from app.utils.agent_access import require_content
from app.utils.document_boundaries import DETECTOR_VERSION
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role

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
            if isinstance(proposal, dict):
                # The worker outbox contains internal paths and recipient sheet IDs.
                proposal.pop("ingest", None)
                proposal.pop("separator_codes", None)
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
    task = queue_split_batch(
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
    require_content(request, record)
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


# ---------------------------------------------------------------------------
# Review page for owners and Tribe admins (/files/splits)
# ---------------------------------------------------------------------------

OPEN_STATUSES = ("proposed", "needs_review")
REVIEW_CHOICES = ("correct", "wrong", "later")
THUMBNAIL_TIMEOUT_SECONDS = 20


class SplitReviewRequest(BaseModel):
    """A person's verdict on one split proposal; ``None`` clears it."""

    review: Literal["correct", "wrong", "later"] | None = None


def _admin_tribes(db: Session, user_id: str | None) -> set[tuple[str, str]]:
    """Return the ``(tenant_id, tribe_id)`` pairs in which *user_id* is a Tribe admin."""
    if not user_id:
        return set()
    rows = (
        db.query(TribeMembership.tenant_id, TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == user_id, TribeMembership.role == "admin")
        .all()
    )
    return {(tenant, tribe) for tenant, tribe in rows}


def _can_review(db: Session, record: FileRecord, user_id: str | None, admin_tribes: set[tuple[str, str]]) -> bool:
    """Owners and editors of the file may judge its proposal, and so may the admin of its Tribe.

    A Tribe admin never sees or judges another member's private document.
    """
    if has_file_role(record, user_id, db, FILE_SHARE_ROLE_EDITOR):
        return True
    key = (cast(str, record.tenant_id), cast(str, record.tribe_id))
    return not record.is_private and key in admin_tribes


def _parts(row: DocumentSplitProposal) -> list[dict]:
    """Return the proposed parts as 1-based page ranges."""
    try:
        proposal = json.loads(row.parts) if row.parts else {}
    except (TypeError, ValueError):
        return []
    parts = []
    for part in proposal.get("parts") or []:
        try:
            parts.append({"start": int(part["start_page"]) + 1, "end": int(part["end_page"]) + 1})
        except (KeyError, TypeError, ValueError):
            continue
    return parts


def _review_item(row: DocumentSplitProposal, record: FileRecord, can_review: bool) -> dict:
    return {
        "file_id": row.file_id,
        "filename": record.original_filename,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "status": row.status,
        "page_count": row.page_count,
        "part_count": row.part_count,
        "confidence": row.confidence,
        "parts": _parts(row),
        "review": row.review,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "can_review": can_review,
    }


@router.get("/document-splits")
@require_login
def list_split_proposals(
    request: Request,
    db: DbSession,
    review: Annotated[Literal["open", "correct", "wrong", "later", "all"], Query()] = "open",
    status_filter: Annotated[Literal["proposed", "needs_review", "all"], Query(alias="status")] = "all",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """List split proposals for the documents the user can see, newest first.

    Goes through the owner filter, so a user sees proposals for their own documents and
    the shared (not private) documents of their Tribes. ``can_review`` says whether the
    user may judge a proposal: owners, editors and Tribe admins may.
    """
    base = (
        db.query(DocumentSplitProposal, FileRecord)
        .join(FileRecord, FileRecord.id == DocumentSplitProposal.file_id)
        .filter(DocumentSplitProposal.status.in_(OPEN_STATUSES))
    )
    base = apply_owner_filter(base, request)

    counts: dict[str, int] = {"open": 0, "correct": 0, "wrong": 0, "later": 0}
    for verdict, n in (
        base.with_entities(DocumentSplitProposal.review, func.count(DocumentSplitProposal.id))
        .group_by(DocumentSplitProposal.review)
        .all()
    ):
        counts["open" if verdict is None else verdict] = counts.get(verdict or "open", 0) + n

    query = base
    if status_filter != "all":
        query = query.filter(DocumentSplitProposal.status == status_filter)
    if review == "open":
        query = query.filter(DocumentSplitProposal.review.is_(None))
    elif review != "all":
        query = query.filter(DocumentSplitProposal.review == review)
    total = query.count()
    rows = query.order_by(DocumentSplitProposal.file_id.desc()).offset(offset).limit(limit).all()
    user_id = get_current_owner_id(request)
    admin_tribes = _admin_tribes(db, user_id)
    return {
        "counts": counts,
        "total": total,
        "items": [_review_item(row, record, _can_review(db, record, user_id, admin_tribes)) for row, record in rows],
    }


@router.post("/document-splits/{file_id}/review")
@require_login
def review_split_proposal(request: Request, file_id: int, body: SplitReviewRequest, db: DbSession) -> dict:
    """Store a verdict on one proposal. It changes neither the file nor the proposal itself."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).first()
    if record is None or row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No split proposal for this file")
    user_id = get_current_owner_id(request)
    if not _can_review(db, record, user_id, _admin_tribes(db, user_id)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to review this proposal")
    row.review = body.review
    row.reviewed_by = user_id if body.review else None
    row.reviewed_at = datetime.now(timezone.utc) if body.review else None
    if body.review:
        from app.utils.attention_items import KIND_SPLIT, close_for_file

        close_for_file(db, KIND_SPLIT, file_id, actor=user_id, channel="web")
    db.commit()
    logger.info("Split proposal reviewed: file_id=%s review=%s", file_id, body.review)
    return _review_item(row, record, True)


# Page thumbnails: at most this many pdftoppm runs per process at once. Every authenticated
# request also holds a database connection for its lifecycle lock, so a page full of
# thumbnails must stay cheap: rendered images are cached on disk and the request's own
# database session is released before rendering.
THUMBNAIL_MAX_PARALLEL = 2
_thumbnail_slots = threading.BoundedSemaphore(THUMBNAIL_MAX_PARALLEL)


def _thumbnail_cache_path(file_id: int, pdf_path: str, page: int, width: int) -> str | None:
    """Return the cache file for one rendered page, keyed by the source file's identity."""
    try:
        stat = os.stat(pdf_path)
    except OSError:
        return None
    key = f"{file_id}-{page}-{width}-{stat.st_size}-{int(stat.st_mtime)}"
    return os.path.join(settings.workdir, "tmp", "split-thumbs", str(file_id), key + ".png")


def _render_thumbnail(pdf_path: str, page: int, width: int) -> bytes | None:
    """Render one page of *pdf_path* as a PNG *width* pixels wide, or ``None`` when that fails."""
    with _thumbnail_slots, tempfile.TemporaryDirectory(prefix="split-thumb-") as work_dir:
        prefix = os.path.join(work_dir, "page")
        command = [
            "pdftoppm",
            "-png",
            "-singlefile",
            "-scale-to-x",
            str(width),
            "-scale-to-y",
            "-1",
            "-f",
            str(page),
            "-l",
            str(page),
            pdf_path,
            prefix,
        ]
        try:
            subprocess.run(  # noqa: S603
                command, check=False, capture_output=True, timeout=THUMBNAIL_TIMEOUT_SECONDS
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.info("Page thumbnail failed: %s", type(exc).__name__)
            return None
        image = prefix + ".png"
        if not os.path.exists(image):
            return None
        with open(image, "rb") as fh:
            return fh.read()


def _cached_thumbnail(file_id: int, pdf_path: str, page: int, width: int) -> bytes | None:
    """Return the page image from the disk cache, rendering and storing it on a miss."""
    cache_path = _thumbnail_cache_path(file_id, pdf_path, page, width)
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, "rb") as fh:
                return fh.read()
        except OSError:
            pass
    image = _render_thumbnail(pdf_path, page, width)
    if image is not None and cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), mode=0o700, exist_ok=True)
            tmp_path = cache_path + ".part"
            with open(tmp_path, "wb") as fh:
                fh.write(image)
            os.replace(tmp_path, cache_path)
        except OSError:
            logger.info("Could not cache page thumbnail for file_id=%s", file_id)
    return image


@router.get("/files/{file_id}/pages/{page}/thumbnail")
@require_login
async def page_thumbnail(
    request: Request,
    file_id: int,
    page: int,
    db: DbSession,
    width: Annotated[int, Query(ge=60, le=1200)] = 200,
) -> Response:
    """Return page *page* (1-based) of the PDF the split check read, as a small PNG."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    require_content(request, record)
    if page < 1:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    path = source_pdf_path(record)
    # Give the connection back before the slow part, so many thumbnails do not pin the pool.
    db.close()
    if not path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="PDF not found")
    image = await run_in_threadpool(_cached_thumbnail, file_id, path, page, width)
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return Response(content=image, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

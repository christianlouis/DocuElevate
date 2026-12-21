"""Review page for merge proposals of single-page scans (#1394).

Lives under ``/files`` next to the split review: a user finds files of their own that are pages of one
document and decides per proposal whether to merge them. The data comes from ``/api/document-merges``.
"""

import logging

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import DocumentMergeProposal
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter()

MERGE_REVIEW_PATH = "/files/merges"


@router.get(MERGE_REVIEW_PATH)
@require_login
async def merge_review_page(request: Request):
    """Render the page; the list itself is loaded by the browser."""
    return templates.TemplateResponse(
        "files/merges.html",
        {"request": request, "app_version": settings.version},
    )


@router.get("/files/archive-sort")
@require_login
async def archive_sort_page(request: Request):
    """Sort an imported archive as copies (#1610); the data comes from ``/api/archive-sort``."""
    return templates.TemplateResponse(
        "files/archive_sort.html",
        {"request": request, "app_version": settings.version},
    )


def count_open_merge_proposals(db: Session, request: Request) -> int:
    """Count the user's merge proposals that still wait for a decision."""
    owner_id = get_current_owner_id(request)
    query = db.query(DocumentMergeProposal.id).filter(DocumentMergeProposal.status == "proposed")
    query = query.filter(
        DocumentMergeProposal.owner_id.is_(None) if owner_id is None else DocumentMergeProposal.owner_id == owner_id
    )
    try:
        return query.count()
    except SQLAlchemyError:
        # The documents page must never fail because of this hint.
        logger.warning("Could not count open merge proposals", exc_info=True)
        db.rollback()
        return 0

"""Review page for split proposals of stack scans (#1355).

Lives under ``/files`` because it is part of a user's documents, not of the system
admin area: every user sees the proposals for the documents they can see, and owners,
editors and Tribe admins can judge them. The data comes from ``/api/document-splits``.
"""

import logging

from fastapi import Depends, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.document_splits import OPEN_STATUSES
from app.models import DocumentSplitProposal, FileRecord
from app.utils.user_scope import apply_owner_filter
from app.views.base import APIRouter, get_db, require_login, settings, templates
from app.views.next_stack import next_stack_page

logger = logging.getLogger(__name__)
router = APIRouter()

SPLIT_REVIEW_PATH = "/files/splits"


@router.get(SPLIT_REVIEW_PATH)
@require_login
def split_review_page(request: Request, db: Session = Depends(get_db)):
    """Render the page; in the classic interface the browser loads the list itself."""
    if (page := next_stack_page(request, db)) is not None:
        return page
    return templates.TemplateResponse(
        "files/splits.html",
        {"request": request, "app_version": settings.version},
    )


def count_open_split_proposals(db: Session, request: Request) -> int:
    """Count split proposals that still wait for a verdict, for the documents the user can see."""
    query = (
        db.query(DocumentSplitProposal.id)
        .join(FileRecord, FileRecord.id == DocumentSplitProposal.file_id)
        .filter(DocumentSplitProposal.status.in_(OPEN_STATUSES), DocumentSplitProposal.review.is_(None))
    )
    try:
        return apply_owner_filter(query, request).count()
    except SQLAlchemyError:
        # The documents page must never fail because of this hint.
        logger.warning("Could not count open split proposals", exc_info=True)
        db.rollback()
        return 0

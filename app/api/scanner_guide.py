"""Live check for the scanner setup guide: which documents arrived since the test scan started."""

from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.utils.file_metadata import stored_metadata
from app.utils.scanner_guide import MAX_ARRIVALS
from app.utils.start_page import own_files
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/scanner-guide", tags=["scanner-guide"])

DbSession = Annotated[Session, Depends(get_db)]


@router.get("/arrivals")
@require_login
def arrivals(request: Request, db: DbSession, since: datetime = Query(...)) -> dict[str, Any]:
    """Return the caller's own documents that arrived at or after *since*, newest first.

    The page polls this every five seconds while a test scan is running. It only reads
    the caller's own documents (``own_files``), so nothing of another user or Tribe shows up.
    """
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    records = (
        own_files(db.query(FileRecord), request, get_current_owner_id(request))
        .filter(FileRecord.created_at >= since, FileRecord.is_duplicate.is_(False))
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .limit(MAX_ARRIVALS)
        .all()
    )
    items = []
    for record in records:
        meta = stored_metadata(record)
        items.append(
            {
                "id": record.id,
                "filename": record.original_filename,
                "title": record.document_title,
                "sender": meta.get("absender") or meta.get("sender"),
                "document_type": meta.get("document_type"),
                "recognised": bool(meta),
            }
        )
    return {"arrived": bool(items), "items": items}

"""Turn pages of a stored scan and process the document again."""

import json
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.files import _editable_file, _metadata_locale, _queue_reprocessing
from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.tasks.batch_tasks import _reprocess_source_path
from app.tasks.document_split import source_pdf_path
from app.utils import document_versions
from app.utils.agent_access import require_content
from app.utils.ai_quality import quality_info
from app.utils.file_metadata import stored_metadata
from app.utils.file_status import get_files_processing_status
from app.utils.i18n import translate
from app.utils.page_turns import MAX_PAGES, PageTurnError, count_pages, stored_turns, turns_after
from app.utils.signed_pdf import is_signed
from app.utils.start_page import invalidate_attention_counts
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/{file_id}/page-turns", tags=["files"])
DbSession = Annotated[Session, Depends(get_db)]


class PageTurns(BaseModel):
    """Clockwise angle by page number, starting at 1, relative to the page as it is shown now."""

    turns: dict[Annotated[int, Field(ge=1)], Literal[90, 180, 270]] = Field(min_length=1, max_length=MAX_PAGES)


def _refuse(request: Request, status_code: int, reason: str) -> HTTPException:
    return HTTPException(status_code, translate(f"turn_pages.error_{reason}", _metadata_locale(request)))


def _files(request: Request, db: Session, file_id: int) -> tuple[FileRecord, str, str]:
    """Return the locked record, the file processing starts from and the PDF the person sees."""
    record = _editable_file(request, file_id, db)
    require_content(request, record)
    source, shown = _reprocess_source_path(record), source_pdf_path(record)
    if not source or not shown:
        raise _refuse(request, 409, "no_file")
    if get_files_processing_status(db, [file_id])[file_id]["status"] == "processing":
        raise _refuse(request, 409, "busy")
    return record, source, shown


def _page_info(request: Request, db: Session, file_id: int) -> dict[str, int]:
    _, _, shown = _files(request, db, file_id)
    db.rollback()  # nothing changes, so the row is free again before the PDF is read
    if is_signed(shown):
        raise _refuse(request, 409, "signed")
    try:
        pages = count_pages(shown)
    except PageTurnError as error:
        raise _refuse(request, 409, error.reason) from None
    if pages > MAX_PAGES:
        raise _refuse(request, 409, "too_many_pages")
    return {"file_id": file_id, "pages": pages}


def _turn(request: Request, db: Session, file_id: int, clicks: dict[int, int]) -> dict[str, Any]:
    record, source, shown = _files(request, db, file_id)
    if is_signed(shown):
        raise _refuse(request, 409, "signed")
    before = record.page_turns
    by_before = record.page_turns_by
    known = stored_turns(record)
    db.rollback()  # comparing the pages takes seconds: do not hold the row meanwhile
    try:
        turns = turns_after(source, shown, clicks, known)
    except PageTurnError as error:
        raise _refuse(request, 409, error.reason) from None

    record, now_source, now_shown = _files(request, db, file_id)
    if (now_source, now_shown, record.page_turns) != (source, shown, before):
        raise _refuse(request, 409, "pages_changed")
    metadata_before = record.ai_metadata
    document_versions.keep_present(db, record)  # with the angles it was made with
    record.page_turns = json.dumps(turns)
    record.page_turns_by = get_current_owner_id(request)
    metadata = stored_metadata(record)
    if metadata.pop("text_repair", None) is not None:
        # The repaired copy was made from the pages as they stood before. The repair may run once more.
        record.ai_metadata = json.dumps(metadata, ensure_ascii=False)
    db.commit()

    info = quality_info(db, [record])[file_id]
    level = info["quality_level"] if info["ai_allowed"] and not info["uses_own_key"] else None
    try:
        task = _queue_reprocessing(db, record, now_source, level)
    except Exception as exc:
        logger.error("Could not queue file %s after turning its pages (%s)", file_id, type(exc).__name__)
        db.rollback()
        record.page_turns, record.page_turns_by, record.ai_metadata = before, by_before, metadata_before
        db.commit()
        raise _refuse(request, 503, "queue") from None
    invalidate_attention_counts(get_current_owner_id(request))
    logger.info("Pages turned: file_id=%s pages=%s task=%s", file_id, len(clicks), task.id)
    return {"status": "queued", "file_id": file_id, "task_id": task.id}


@router.get("", summary="Number of pages that can be turned")
@require_login
async def get_page_info(request: Request, file_id: int, db: DbSession) -> dict[str, int]:
    """Return the page count, or 409 with the reason why the pages cannot be turned now."""
    return await run_in_threadpool(_page_info, request, db, file_id)


@router.post("", status_code=202, summary="Turn pages and process the document again")
@require_login
async def turn_pages(request: Request, file_id: int, body: PageTurns, db: DbSession) -> dict[str, Any]:
    """Remember how the pages stand and run the whole processing again. The original file is not changed."""
    return await run_in_threadpool(_turn, request, db, file_id, dict(body.turns))

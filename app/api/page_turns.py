"""Turn, mirror, crop, move or leave out pages of a stored scan and process the document again."""

import hashlib
import json
import logging
import os
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.api.document_splits import _cached_thumbnail
from app.api.files import _editable_file, _metadata_locale, _queue_reprocessing
from app.auth import require_login
from app.database import get_db
from app.models import DocumentSplitProposal, FileRecord
from app.tasks.batch_tasks import _reprocess_source_path
from app.tasks.document_split import source_pdf_path
from app.utils import document_versions
from app.utils.agent_access import require_content
from app.utils.ai_quality import quality_info
from app.utils.attention_items import KIND_SPLIT, STATE_OBSOLETE, close_for_file
from app.utils.file_metadata import stored_metadata
from app.utils.file_status import get_files_processing_status
from app.utils.i18n import translate
from app.utils.page_turns import (
    MAX_PAGES,
    PageEdits,
    PageTurnError,
    edits_after,
    original_pages,
    pages_now,
    picture_page,
    source_is_pdf,
    stored_edits,
)
from app.utils.signed_pdf import is_signed
from app.utils.split_edit import LOCKED_STATUSES
from app.utils.start_page import invalidate_attention_counts
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/{file_id}/page-turns", tags=["files"])
DbSession = Annotated[Session, Depends(get_db)]


class PageChange(BaseModel):
    """How one page of the original has to stand: first cropped, then mirrored left to right, then turned."""

    page: int = Field(ge=1, description="Number of the page in the original")
    turn: Literal[0, 90, 180, 270] = Field(0, description="Clockwise angle")
    mirror: bool = False
    crop: tuple[float, float, float, float] | None = Field(
        None, description="Left, top, right and bottom of the part that stays visible, from 0 to 1"
    )


class PageTurns(BaseModel):
    """Either ``turns``, relative to the pages as they are shown now, or ``pages`` with all pages that stay."""

    turns: dict[Annotated[int, Field(ge=1)], Literal[90, 180, 270]] | None = Field(
        None, min_length=1, max_length=MAX_PAGES
    )
    pages: list[PageChange] | None = Field(None, min_length=1, max_length=MAX_PAGES)
    as_scanned: bool = Field(False, description="Leave out the automatic straightening and cropping")
    state: str | None = Field(None, max_length=64, description="The state that GET returned; required with pages")

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        if (self.turns is None) == (self.pages is None):
            raise ValueError("Send either turns or pages")
        if self.pages is not None:
            if not self.state:
                raise ValueError("Send the state together with pages")
            # The number of pages is checked once the original has been read.
            self.edits(max(page.page for page in self.pages))
        elif self.as_scanned:
            raise ValueError("Send as_scanned together with pages")
        return self

    def edits(self, total: int) -> PageEdits:
        """Return the pages as chosen, out of *total*. Raises ValueError when they make no sense."""
        pages = [page.model_dump() for page in self.pages or []]
        return PageEdits.from_data({"total": total, "pages": pages, "as_scanned": self.as_scanned})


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


def _state(record: FileRecord, source: str, shown: str) -> str:
    """Name what the window was opened with, so that nobody saves over a change they did not see."""
    parts = [source, str(os.stat(source).st_mtime_ns), shown, str(os.stat(shown).st_mtime_ns), record.page_turns]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def _refuse_signed(request: Request, shown: str) -> None:
    if is_signed(shown):
        raise _refuse(request, 409, "signed")


def _page_info(request: Request, db: Session, file_id: int) -> dict[str, Any]:
    record, source, shown = _files(request, db, file_id)
    state, known = _state(record, source, shown), stored_edits(record)
    _refuse_signed(request, shown)
    db.rollback()  # nothing changes, so the row is free again before the pages are compared
    try:
        now = pages_now(source, shown, known)
    except PageTurnError as error:
        raise _refuse(request, 409, error.reason) from None
    return {
        "file_id": file_id,
        "pages": now.edits.total,
        "full": now.full,
        "can_crop": now.can_crop,
        "as_scanned": now.edits.as_scanned,
        "arrangement": [
            {"page": page.page, "turn": page.turn, "mirror": page.mirror, "crop": page.crop} for page in now.edits.pages
        ],
        "empty": now.empty,
        "state": state,
    }


def _picture(request: Request, db: Session, file_id: int, page: int, width: int) -> Response:
    record = _editable_file(request, file_id, db)
    require_content(request, record)
    source = _reprocess_source_path(record)
    db.rollback()
    if not source:
        raise HTTPException(404, "Page not found")
    is_pdf = source_is_pdf(source)
    image = _cached_thumbnail(file_id, source, page, width) if is_pdf else picture_page(source, page, width)
    if image is None:
        raise HTTPException(404, "Page not found")
    return Response(image, media_type="image/png", headers={"Cache-Control": "private, max-age=60"})


def _chosen(request: Request, body: PageTurns, source: str, shown: str, known: PageEdits | None) -> PageEdits:
    """Return how the pages have to stand from now on."""
    try:
        if body.turns is not None:
            return edits_after(source, shown, dict(body.turns), known)
        total, can_crop = original_pages(source, shown, known)
    except PageTurnError as error:
        raise _refuse(request, 409, error.reason) from None
    try:
        edits = body.edits(total)
    except ValueError:
        raise _refuse(request, 409, "pages_changed") from None
    if not can_crop and any(page.crop for page in edits.pages):
        raise _refuse(request, 409, "no_crop")
    return edits


def _proposal(request: Request, db: Session, file_id: int) -> DocumentSplitProposal | None:
    """Return the division into letters that the new order makes useless. A scan that is split keeps its pages."""
    row = db.query(DocumentSplitProposal).filter_by(file_id=file_id).first()
    if row is not None and row.status in LOCKED_STATUSES:
        raise _refuse(request, 409, "split")
    return row


def _turn(request: Request, db: Session, file_id: int, body: PageTurns) -> dict[str, Any]:
    record, source, shown = _files(request, db, file_id)
    _refuse_signed(request, shown)
    before = record.page_turns
    by_before = record.page_turns_by
    known = stored_edits(record)
    state = _state(record, source, shown)
    if body.pages is not None and body.state != state:
        raise _refuse(request, 409, "pages_changed")
    db.rollback()  # comparing the pages takes seconds: do not hold the row meanwhile
    edits = _chosen(request, body, source, shown, known)

    record, now_source, now_shown = _files(request, db, file_id)
    if (now_source, now_shown, record.page_turns) != (source, shown, before):
        raise _refuse(request, 409, "pages_changed")
    places = [page.page for page in edits.pages]
    moved = places != ([page.page for page in known.pages] if known else list(range(1, edits.total + 1)))
    proposal = _proposal(request, db, file_id) if moved else None
    metadata_before = record.ai_metadata
    document_versions.keep_present(db, record)  # with the changes it was made with
    record.page_turns = json.dumps(edits.to_data())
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
        logger.error("Could not queue file %s after changing its pages (%s)", file_id, type(exc).__name__)
        db.rollback()
        record.page_turns, record.page_turns_by, record.ai_metadata = before, by_before, metadata_before
        db.commit()
        raise _refuse(request, 503, "queue") from None
    if proposal is not None:
        # It counts the pages as they were. A person can start a new one at any time.
        db.delete(proposal)
        close_for_file(db, KIND_SPLIT, file_id, actor=get_current_owner_id(request), state=STATE_OBSOLETE)
        db.commit()
    invalidate_attention_counts(get_current_owner_id(request))
    logger.info("Pages changed: file_id=%s pages=%s task=%s", file_id, len(edits.pages), task.id)
    return {"status": "queued", "file_id": file_id, "task_id": task.id}


@router.get("", summary="How the pages stand now")
@require_login
async def get_page_info(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return how the pages stand, or 409 with the reason why they cannot be changed now."""
    return await run_in_threadpool(_page_info, request, db, file_id)


@router.get("/pages/{page}/picture", summary="A page of the original")
@require_login
async def get_picture(
    request: Request,
    file_id: int,
    page: Annotated[int, Path(ge=1, le=MAX_PAGES)],
    db: DbSession,
    width: Annotated[int, Query(ge=60, le=1600)] = 400,
) -> Response:
    """Return one page as it came in, as a PNG. The window for changing pages shows the changes on top of it."""
    return await run_in_threadpool(_picture, request, db, file_id, page, width)


@router.post("", status_code=202, summary="Change pages and process the document again")
@require_login
async def turn_pages(request: Request, file_id: int, body: PageTurns, db: DbSession) -> dict[str, Any]:
    """Remember how the pages stand and run the whole processing again. The original file is not changed."""
    return await run_in_threadpool(_turn, request, db, file_id, body)

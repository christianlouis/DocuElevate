"""Correct the recognized text of a scan line by line (#2088)."""

import hashlib
import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.files import _editable_file, _metadata_locale
from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.tasks.correct_text import write_corrected_text
from app.utils.agent_access import require_content
from app.utils.file_status import get_files_processing_status
from app.utils.i18n import translate
from app.utils.page_turns import PageTurnError, count_pages, stored_edits
from app.utils.signed_pdf import is_signed
from app.utils.text_corrections import (
    MAX_CORRECTIONS,
    MAX_LINE,
    Correction,
    TextCorrectionError,
    TextPage,
    add_corrections,
    check_text,
    correct_page,
    line_text,
    original_page,
    read_page,
    shown_page,
    stored_corrections,
    tidy,
    to_json,
)
from app.utils.text_doubts import ai_possible, doubts, suggestions
from app.utils.text_layer_backfill import processed_pdf
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/{file_id}/text", tags=["files"])
DbSession = Annotated[Session, Depends(get_db)]
PageNumber = Annotated[int, Path(ge=1, le=10_000)]


class LineChange(BaseModel):
    """One corrected line."""

    line: int = Field(ge=0, description="Its place on the page, from 0")
    old: str = Field(max_length=MAX_LINE * 4, description="The line as it was shown")
    text: str = Field(max_length=MAX_LINE, description="The line as it is right; empty takes it out of the text")


class TextChange(BaseModel):
    """The corrected lines of one page, and corrections that are no longer needed."""

    page: int = Field(ge=1)
    state: str = Field(max_length=64, description="The state that GET returned")
    lines: list[LineChange] = Field(default_factory=list, max_length=500)
    forget: list[Annotated[str, Field(max_length=64)]] = Field(
        default_factory=list, max_length=500, description="Lost corrections to drop, by their id"
    )


def _refuse(request: Request, status_code: int, reason: str) -> HTTPException:
    return HTTPException(status_code, translate(f"correct_text.error_{reason}", _metadata_locale(request)))


def _file(request: Request, db: Session, file_id: int) -> tuple[FileRecord, str]:
    """Return the locked record and the PDF whose text may be corrected."""
    record = _editable_file(request, file_id, db)
    require_content(request, record)
    path = processed_pdf(record)
    if path is None:
        raise _refuse(request, 409, "no_file")
    if is_signed(path):
        raise _refuse(request, 409, "signed")
    if get_files_processing_status(db, [file_id])[file_id]["status"] == "processing":
        raise _refuse(request, 409, "busy")
    return record, str(path)


def _name(data: Any) -> str:
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:32]


def _state(record: FileRecord) -> str:
    """Change when the pages change. Whether a line is still the same is checked line by line."""
    return _name([record.id, record.page_turns])


def _page(request: Request, record: FileRecord, path: str, number: int) -> TextPage:
    """Read a page with the corrections that are not in the PDF yet."""
    try:
        page = read_page(path, number)
    except TextCorrectionError as error:
        raise _refuse(request, 404 if error.reason == "no_page" else 409, error.reason) from None
    here = original_page(stored_edits(record), number)
    waiting = [one.waiting for one in stored_corrections(record) if one.page == here and one.present is not None]
    return correct_page(page, waiting)[0] if page.can_correct else page


def _overview(request: Request, db: Session, file_id: int) -> dict[str, Any]:
    record, path = _file(request, db, file_id)
    try:
        pages = count_pages(path)
    except PageTurnError:
        raise _refuse(request, 409, "unreadable") from None
    edits = stored_edits(record)
    lost = [
        {"id": _name(one.to_data()), "page": shown_page(edits, one.page), "old": one.old, "new": one.new}
        for one in stored_corrections(record)
        if one.lost
    ]
    return {
        "file_id": file_id,
        "pages": pages,
        "ai": ai_possible(db, record),
        "lost": lost,
        "state": _state(record),
    }


def _lines(request: Request, db: Session, file_id: int, number: int) -> dict[str, Any]:
    record, path = _file(request, db, file_id)
    state = _state(record)
    db.rollback()  # nothing changes, so the row is free again before the page is read
    page = _page(request, record, path, number)
    return {
        "page": number,
        "can_correct": page.can_correct,
        "lines": [
            {
                "text": line_text(line),
                "box": page.box(line),
                "words": [{"text": word.text, "box": page.box((word,))} for word in line],
            }
            for line in page.lines
        ],
        "state": state,
    }


def _doubts(request: Request, db: Session, file_id: int, number: int) -> dict[str, Any]:
    record, path = _file(request, db, file_id)
    db.rollback()
    page = _page(request, record, path, number)
    try:
        return {"words": doubts(path, number, page) if page.can_correct and page.lines else []}
    except TextCorrectionError as error:
        raise _refuse(request, 503, error.reason) from None


def _suggest(request: Request, db: Session, file_id: int, number: int) -> dict[str, Any]:
    record, path = _file(request, db, file_id)
    if not ai_possible(db, record):
        raise _refuse(request, 409, "ai_off")
    db.rollback()
    page = _page(request, record, path, number)
    if not page.can_correct:
        raise _refuse(request, 409, "own_text")
    try:
        return {"lines": suggestions(record, page) if page.lines else []}
    except Exception as exc:  # noqa: BLE001 - whatever the provider raises, nothing was changed
        logger.warning("No suggestions for the text of file %s (%s)", file_id, type(exc).__name__)
        raise _refuse(request, 502, "ai_failed") from None


def _corrections(request: Request, page: TextPage, original: int, lines: list[LineChange]) -> list[Correction]:
    if lines and not page.can_correct:
        raise _refuse(request, 409, "own_text")
    found = []
    for change in lines:
        same = [number for number, line in enumerate(page.lines) if line_text(line) == change.old]
        if not same:
            raise _refuse(request, 409, "changed")
        line = page.lines[min(same, key=lambda number: abs(number - change.line))]
        new = tidy(change.text)
        try:
            check_text(new)
        except TextCorrectionError as error:
            raise _refuse(request, 422, error.reason) from None
        found.append(Correction(original, page.box(line), change.old, new))
    return found


def _save(request: Request, db: Session, file_id: int, body: TextChange) -> dict[str, Any]:
    record, path = _file(request, db, file_id)
    if _state(record) != body.state:
        raise _refuse(request, 409, "changed")
    page = _page(request, record, path, body.page)
    new = _corrections(request, page, original_page(stored_edits(record), body.page), body.lines)
    known = stored_corrections(record)
    kept = [one for one in known if not (one.lost and _name(one.to_data()) in body.forget)]
    corrections = add_corrections(kept, new)
    if len(corrections) > MAX_CORRECTIONS:
        raise _refuse(request, 409, "too_many")
    before, by_before = record.text_corrections, record.text_corrections_by
    record.text_corrections = to_json(corrections)
    record.text_corrections_by = get_current_owner_id(request)
    db.commit()
    if new:
        try:
            write_corrected_text.delay(file_id)
        except Exception as exc:
            logger.error("Could not queue the corrected text of file %s (%s)", file_id, type(exc).__name__)
            record.text_corrections, record.text_corrections_by = before, by_before
            db.commit()
            raise _refuse(request, 503, "queue") from None
    logger.info("Text corrected: file_id=%s lines=%s", file_id, len(new))
    return {"status": "queued" if new else "done", "file_id": file_id, "state": _state(record)}


@router.get("", summary="What can be corrected in the recognized text")
@require_login
async def get_text(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return the number of pages and the corrections whose line the last run did not find."""
    return await run_in_threadpool(_overview, request, db, file_id)


@router.get("/pages/{page}", summary="The recognized lines of one page")
@require_login
async def get_lines(request: Request, file_id: int, page: PageNumber, db: DbSession) -> dict[str, Any]:
    """Return the lines with their places, as parts of the width and height of the page."""
    return await run_in_threadpool(_lines, request, db, file_id, page)


@router.get("/pages/{page}/doubts", summary="Words the OCR is not sure of")
@require_login
async def get_doubts(request: Request, file_id: int, page: PageNumber, db: DbSession) -> dict[str, Any]:
    """Read the page once more on this server and return the doubtful words, those with digits first."""
    return await run_in_threadpool(_doubts, request, db, file_id, page)


@router.post("/pages/{page}/suggestions", summary="Let the AI suggest corrections for one page")
@require_login
async def suggest_lines(request: Request, file_id: int, page: PageNumber, db: DbSession) -> dict[str, Any]:
    """Return suggestions. Nothing is changed until a person saves them."""
    return await run_in_threadpool(_suggest, request, db, file_id, page)


@router.post("", status_code=202, summary="Save corrected lines")
@require_login
async def save_text(request: Request, file_id: int, body: TextChange, db: DbSession) -> dict[str, Any]:
    """Remember the corrected lines and write them into the filed PDF and the search. The original stays as it is."""
    return await run_in_threadpool(_save, request, db, file_id, body)

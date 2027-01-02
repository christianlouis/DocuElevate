"""The number on a paper original, where the paper lies (#1949), and whether it has to be kept (#1950)."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.files import _editable_file, _metadata_locale
from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.services import paper_originals as service
from app.tasks.paper_number import send_paper_number
from app.utils.i18n import translate
from app.utils.paper_keep import hint_for
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)
router = APIRouter(tags=["paper originals"])
DbSession = Annotated[Session, Depends(get_db)]


class PaperBody(BaseModel):
    """A number that is on the paper already, and where the paper lies. Both may be left out."""

    model_config = ConfigDict(extra="forbid")

    number: int | None = Field(default=None, ge=1, le=service.MAX_NUMBER, description="Empty: keep it, or the next one")
    place: str | None = Field(default=None, max_length=service.MAX_PLACE, description="Empty: unchanged")


def _shown(db: Session, request: Request, record: FileRecord) -> dict[str, Any]:
    paper = service.paper_of(db, int(record.id))
    hint = hint_for(db, record)
    locale = _metadata_locale(request)
    return {
        "file_id": int(record.id),
        "number": paper.number if paper else None,
        "place": paper.place if paper else "",
        "paperless": paper.paperless_state if paper else None,
        "keep": None
        if hint is None
        else {
            "answer": hint.answer,
            "until": hint.until.isoformat() if hint.until else None,
            "reason": " ".join(translate(key, locale) for key in (hint.reason_key, hint.note_key) if key) or None,
            "source": hint.source[0] if hint.source else None,
            "source_url": hint.source[1] if hint.source else None,
        },
    }


def _tell_paperless(file_id: int, previous: int | None) -> None:
    try:
        send_paper_number.delay(file_id, previous)
    except Exception as exc:  # noqa: BLE001 - the number is saved
        logger.warning("Could not queue the paper number of file %s: %s", file_id, type(exc).__name__)


@router.get("/files/{file_id}/paper", summary="Number and place of the paper original")
@require_login
def get_paper(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return the number on the paper and where it lies, and whether it has to be kept when that hint is on."""
    record = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id == file_id).first()
    if record is None:
        raise HTTPException(404, translate("metadata.not_found", _metadata_locale(request)))
    return _shown(db, request, record)


@router.put("/files/{file_id}/paper", summary="Give the paper original a number, or note where it lies")
@require_login
def put_paper(request: Request, file_id: int, body: PaperBody, db: DbSession) -> dict[str, Any]:
    """Without ``number`` the letter keeps its number or gets the next free one. A number is never given twice."""
    record = _editable_file(request, file_id, db)
    before = service.paper_of(db, file_id)
    previous = int(before.number) if before else None
    try:
        paper = service.assign(db, record, body.number, body.place)
    except service.NumberTaken as exc:
        db.rollback()
        raise HTTPException(409, translate("paper.error_taken", _metadata_locale(request))) from exc
    except service.SeriesFull as exc:
        db.rollback()
        raise HTTPException(409, translate("paper.error_full", _metadata_locale(request))) from exc
    changed = paper.number != previous
    db.commit()
    if changed:
        _tell_paperless(file_id, previous)
    return _shown(db, request, record)


@router.delete("/files/{file_id}/paper", summary="Take the number off the letter")
@require_login
def delete_paper(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Forget number and place. The number is not given to another letter, and the letter itself stays."""
    record = _editable_file(request, file_id, db)
    previous = service.remove(db, record)
    db.commit()
    if previous is not None:
        _tell_paperless(file_id, previous)
    return _shown(db, request, record)


@router.get("/paper", summary="Find a letter by the number on its paper")
@require_login
def find_paper(
    request: Request, db: DbSession, number: Annotated[int, Query(ge=1, le=service.MAX_NUMBER)]
) -> dict[str, Any]:
    """Return the letters you may see whose paper has this number: mostly one."""
    hits = service.find_by_number(db, request, str(number))
    return {"letters": [{"file_id": one.file_id, "title": one.title, "place": one.place} for one in hits]}

"""The picture of the own signature for letters (#2061). Only its owner can see, change or use it."""

from __future__ import annotations

import base64
from typing import Annotated, Any

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.reply_drafts import DbSession, author
from app.auth import require_login
from app.services import signature as service
from app.utils.i18n import detect_language, translate

router = APIRouter(prefix="/letters/signature", tags=["letters"])


class Size(BaseModel):
    """How wide the picture is printed."""

    width_mm: int = Field(ge=service.MIN_WIDTH_MM, le=service.MAX_WIDTH_MM)


def _refused(request: Request, exc: service.SignatureError) -> HTTPException:
    text = translate(f"signature.error_{exc.key}", detect_language(request))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, text)


def _view(db: Session, owner_id: str, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    stored = service.load(db, owner_id)
    if stored is None:
        return {"stored": False, "picture": None, "width_mm": None}
    picture = f"data:image/png;base64,{base64.b64encode(stored.png).decode()}"
    return {"stored": True, "picture": picture, "width_mm": stored.width_mm}


@router.get("", summary="The own signature")
@require_login
def get_signature(request: Request, response: Response, db: DbSession) -> dict[str, Any]:
    """Return the picture and its printed width."""
    return _view(db, author(request), response)


@router.put("", summary="Upload the own signature")
@require_login
def put_signature(
    request: Request, response: Response, db: DbSession, file: Annotated[UploadFile, File()]
) -> dict[str, Any]:
    """Take a photo or scan. The paper is taken out, the size is chosen, and the upload itself is not kept."""
    owner_id = author(request)
    data = file.file.read(service.MAX_BYTES + 1)
    try:
        if len(data) > service.MAX_BYTES:
            raise service.SignatureError("size")
        service.store(db, owner_id, data)
    except service.SignatureError as exc:
        raise _refused(request, exc) from exc
    db.commit()
    return _view(db, owner_id, response)


@router.patch("", summary="Change the printed width")
@require_login
def patch_signature(request: Request, response: Response, body: Size, db: DbSession) -> dict[str, Any]:
    """Print the signature wider or narrower."""
    owner_id = author(request)
    if not service.resize(db, owner_id, body.width_mm):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No signature")
    db.commit()
    return _view(db, owner_id, response)


@router.delete("", summary="Remove the own signature")
@require_login
def delete_signature(request: Request, response: Response, db: DbSession) -> dict[str, Any]:
    """Delete the picture. Letters that are filed already keep it."""
    owner_id = author(request)
    service.remove(db, owner_id)
    db.commit()
    return _view(db, owner_id, response)

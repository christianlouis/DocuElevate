"""How own letters look (#2072): the gallery, its pictures and templates under an own name."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.reply_drafts import DbSession, LookBody, LookName, author
from app.auth import require_login
from app.services import letter_looks as service
from app.services.letter_layout import LOOKS, look_of
from app.services.letter_pdf import LetterError
from app.utils.i18n import detect_language, translate

router = APIRouter(prefix="/letters/looks", tags=["letters"])


class OwnLook(BaseModel):
    """A look to keep."""

    name: LookName
    look: LookBody


def _list(db: Session, owner_id: str) -> dict[str, Any]:
    return {
        "templates": [{"template": name, "look": look_of({"template": name})} for name in LOOKS["templates"]],
        "own": service.own_looks(db, owner_id),
        "layouts": LOOKS["layouts"],
        "colours": LOOKS["colours"],
        "fonts": list(LOOKS["fonts"]),
    }


@router.get("", summary="Looks for letters")
@require_login
def get_looks(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the templates, the own ones and everything that can be combined."""
    return _list(db, author(request))


@router.get("/picture", summary="An invented letter in a look", response_class=Response)
@require_login
def get_picture(request: Request, look: Annotated[LookBody, Query()], db: DbSession) -> Response:
    """Return a picture for the gallery."""
    owner_id = author(request)
    try:
        picture = service.picture(db, owner_id, look.model_dump(exclude_none=True))
    except LetterError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The picture cannot be drawn") from exc
    return Response(picture, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@router.post("", status_code=status.HTTP_201_CREATED, summary="Save a look under an own name")
@require_login
def post_look(request: Request, body: OwnLook, db: DbSession) -> dict[str, Any]:
    """Keep the look for later letters. The same name is replaced."""
    look_id = service.save_look(db, author(request), body.name, body.look.model_dump(exclude_none=True))
    if look_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, translate("look.too_many", detect_language(request)))
    db.commit()
    return {"id": look_id}


@router.delete("/{look_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Remove an own look")
@require_login
def delete_look(request: Request, look_id: int, db: DbSession) -> None:
    """Remove a template. Letters that use it keep their look."""
    if not service.remove_look(db, author(request), look_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    db.commit()

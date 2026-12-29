"""Own fonts for letters (#2060). A file goes in and never comes out again, also not for its owner."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status

from app.api.reply_drafts import DbSession, LookName, author
from app.auth import require_login
from app.services import letter_fonts as service
from app.utils.i18n import detect_language, translate

router = APIRouter(prefix="/letters/fonts", tags=["letters"])


@router.get("", summary="Own fonts")
@require_login
def get_fonts(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return the names of the own fonts."""
    return service.fonts_of(db, author(request))


@router.post("", status_code=status.HTTP_201_CREATED, summary="Upload an own font")
@require_login
def post_font(
    request: Request,
    db: DbSession,
    name: Annotated[LookName, Form()],
    regular: Annotated[UploadFile, File(description="TTF or OTF, up to 5 MB")],
    bold: Annotated[UploadFile | None, File(description="For the name and the subject")] = None,
    licensed: Annotated[bool, Form(description="The licence covers this use")] = False,
) -> list[dict[str, Any]]:
    """Keep a font for the own letters. Returns all own fonts."""
    owner_id = author(request)
    try:
        if not licensed:
            raise service.FontError("licence")
        files = [one.file.read(service.MAX_BYTES + 1) if one and one.filename else None for one in (regular, bold)]
        if not name.isprintable() or not files[0]:
            raise service.FontError("broken")
        service.store(db, owner_id, name, files[0], files[1])
    except service.FontError as exc:
        text = translate(f"font.error_{exc.key}", detect_language(request))
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, text) from exc
    db.commit()
    return service.fonts_of(db, owner_id)


@router.delete("/{font_id}", summary="Remove an own font")
@require_login
def delete_font(request: Request, font_id: int, db: DbSession) -> list[dict[str, Any]]:
    """Delete the files. Letters that are filed keep their look. Returns the fonts that are left."""
    owner_id = author(request)
    if not service.remove(db, owner_id, font_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    db.commit()
    return service.fonts_of(db, owner_id)

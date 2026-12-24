"""API for the own look of the instance and of each Tribe (#1442).

``/admin/branding`` is for the operator, ``/tribes/{id}/branding`` for the admins of that Tribe and the operator.
Both offer the same calls. ``/branding`` tells the iPhone app the look of the signed-in person (#1928).
Nobody can send CSS: colours are checked, everything else is chosen from a list, and uploads are pictures that are
drawn anew here or fonts in one format.
"""

from __future__ import annotations

import io
import logging
import re
import uuid
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import Branding, BrandingFile, Tribe, TribeMembership
from app.utils.audit_service import record_event_from_request
from app.utils.brand_colors import is_readable, normalize_hex, readable
from app.utils.branding import (
    CORNERS,
    DEFAULT_ACCENT,
    FILE_COLUMNS,
    FONTS,
    INSTANCE,
    OWN_FONT,
    SYSTEM_FONT,
    Look,
    file_url,
    is_brandable,
    load_brand,
    look_of,
    style_parts,
)
from app.utils.i18n import detect_language, translate
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(tags=["branding"])

DbSession = Annotated[Session, Depends(get_db)]
FileKind = Literal["logo", "logo_dark", "icon", "font"]

MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_FONT_BYTES = 1024 * 1024
MAX_PIXELS = 16_000_000
_IMAGE_SIZE = {"logo": (640, 192), "logo_dark": (640, 192), "icon": (192, 192)}
_FORMATS = ("PNG", "JPEG", "WEBP")
# No quotes, backslashes, angle or curly brackets: the name also stands in scripts, mail headers and texts with gaps.
_NAME = re.compile(r"[^\x00-\x1f\x7f\"\\<>{}`\u2028\u2029]{1,40}")
_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,38})[a-z0-9]")


class BrandingUpdate(BaseModel):
    """A complete look. A field that is missing or empty falls back to the instance, or to the built-in look."""

    product_name: str | None = Field(default=None, max_length=200)
    accent: str | None = Field(default=None, max_length=20)
    neutral: str | None = Field(default=None, max_length=20)
    font: str | None = Field(default=None, max_length=30)
    corners: str | None = Field(default=None, max_length=10)
    footer_text: str | None = Field(default=None, max_length=200)
    support_url: str | None = Field(default=None, max_length=500)
    login_slug: str | None = Field(default=None, max_length=60, description="Tribes only: name in /t/<name>")
    tribes_allowed: bool | None = Field(default=None, description="Instance only: Tribes may have their own look")
    tribes_public: bool | None = Field(default=None, description="Instance only: outsiders may see a Tribe's look")


def _problem(request: Request, key: str, field: str, **extra: Any) -> HTTPException:
    """Return a 422 with a text in the person's language and the field it is about."""
    message = translate(f"branding.error_{key}", detect_language(request))
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail={"message": message, "field": field, **extra}
    )


def _admin_scope(request: Request) -> str:
    from app.auth import require_admin_when_auth_enabled

    require_admin_when_auth_enabled(request)
    return INSTANCE


def _tribe_scope(request: Request, tribe_id: str, db: DbSession) -> str:
    """Return the scope of a Tribe for its admins and the operator; 404 for everybody who is not in it."""
    from app.auth import get_admin_user

    user_id = get_current_owner_id(request)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    operator = get_admin_user(request) is not None
    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == user_id)
        .first()
    )
    if (membership is None and not operator) or not is_brandable(db, db.get(Tribe, tribe_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe not found")
    if not operator and (membership is None or membership.role != "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tribe administrator access is required")
    return tribe_id


AdminScope = Annotated[str, Depends(_admin_scope)]
TribeScope = Annotated[str, Depends(_tribe_scope)]


def _tribes_allowed(db: Session) -> bool:
    row = db.get(Branding, INSTANCE)
    return row is None or bool(row.tribes_allowed)


def _require_allowed(request: Request, db: Session, scope: str) -> None:
    if scope != INSTANCE and not _tribes_allowed(db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=translate("branding.not_allowed", detect_language(request)),
        )


def _row(db: Session, scope: str) -> Branding:
    """Return the row of *scope*, created when it is missing."""
    row = db.get(Branding, scope)
    if row is None:
        row = Branding(
            scope=scope, tribe_id=None if scope == INSTANCE else scope, tribes_allowed=True, tribes_public=False
        )
        db.add(row)
        db.flush()
    return row


def _payload(db: Session, scope: str) -> dict[str, Any]:
    row = db.get(Branding, scope)
    instance = db.get(Branding, INSTANCE)
    base = Look() if scope == INSTANCE else look_of(instance)
    own = look_of(row)
    public = bool(instance is not None and instance.tribes_public)
    host = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")

    def fields(look: Look) -> dict[str, Any]:
        values = {
            name: getattr(look, name)
            for name in ("product_name", "accent", "neutral", "font", "corners", "footer_text", "support_url")
        }
        return values | {"files": {kind: file_url(getattr(look, column)) for kind, column in FILE_COLUMNS.items()}}

    payload = {"own": fields(own), "inherited": fields(base), "preview": style_parts(own.over(base))}
    if scope == INSTANCE:
        payload["tribes_allowed"] = row is None or bool(row.tribes_allowed)
        payload["tribes_public"] = public
    else:
        payload["allowed"] = instance is None or bool(instance.tribes_allowed)
        payload["login_allowed"] = public
        payload["login_slug"] = row.login_slug if row is not None else None
        payload["login_base"] = f"{host}/t/"
    return payload


def _clean(request: Request, body: BrandingUpdate, base: Look, *, has_font: bool) -> dict[str, str | None]:
    """Return the checked values of *body*. Raises 422 naming the field that is wrong."""
    values: dict[str, str | None] = {}
    name = " ".join((body.product_name or "").split())
    if name and not _NAME.fullmatch(name):
        raise _problem(request, "name", "product_name")
    values["product_name"] = name or None
    for field in ("accent", "neutral"):
        raw = getattr(body, field)
        try:
            values[field] = normalize_hex(raw) if raw and raw.strip() else None
        except ValueError as exc:
            raise _problem(request, "color", field) from exc
    accent = values["accent"] or base.accent or DEFAULT_ACCENT
    tint = values["neutral"] or (None if values["accent"] else base.neutral)
    if not is_readable(accent, tint):
        raise _problem(request, "contrast", "accent", suggestion=readable(accent, tint))
    values["font"] = body.font or None
    if values["font"] not in {None, SYSTEM_FONT, *FONTS} and not (values["font"] == OWN_FONT and has_font):
        raise _problem(request, "font_missing" if values["font"] == OWN_FONT else "choice", "font")
    values["corners"] = body.corners or None
    if values["corners"] not in {None, *CORNERS}:
        raise _problem(request, "choice", "corners")
    values["footer_text"] = " ".join((body.footer_text or "").split()) or None
    values["support_url"] = _support_url(request, body.support_url)
    return values


def _is_address(text: str) -> bool:
    name, _at, domain = text.partition("@")
    return bool(name) and "@" not in domain and "." in domain.strip(".")


def _support_url(request: Request, value: str | None) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    if "@" in text and not re.search(r"[:/?#]", text):  # just a mail address
        text = f"mailto:{text}"
    try:
        parts = urlsplit(text)
        valid = (parts.scheme in ("https", "http") and bool(parts.hostname)) or (
            parts.scheme == "mailto" and _is_address(parts.path)
        )
    except ValueError:
        valid = False
    if not valid or re.search(r"[\s<>\"'\\]|[\x00-\x1f]", text):
        raise _problem(request, "support_url", "support_url")
    return text


def _login_slug(request: Request, value: str | None) -> str | None:
    slug = (value or "").strip().lower()
    if slug and not _SLUG.fullmatch(slug):
        raise _problem(request, "slug", "login_slug")
    return slug or None


def _save(request: Request, db: Session, scope: str, body: BrandingUpdate) -> dict[str, Any]:
    _require_allowed(request, db, scope)
    base = Look() if scope == INSTANCE else look_of(db.get(Branding, INSTANCE))
    before = look_of(db.get(Branding, scope))
    values = _clean(request, body, base, has_font=bool(before.font_id))
    slug = None if scope == INSTANCE else _login_slug(request, body.login_slug)
    person = get_current_owner_id(request)  # Before the first write: it may use a database connection of its own.
    row = _row(db, scope)
    changed = sorted(name for name, value in values.items() if getattr(before, name) != value)
    for name, value in values.items():
        setattr(row, name, value)
    if scope == INSTANCE:
        for switch in ("tribes_allowed", "tribes_public"):
            wanted = getattr(body, switch)
            if wanted is not None and bool(getattr(row, switch)) != wanted:
                setattr(row, switch, wanted)
                changed.append(switch)
    elif slug != row.login_slug:
        row.login_slug = slug
        changed.append("login_slug")
    row.updated_by = person
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise _problem(request, "slug_taken", "login_slug") from exc
    if changed:
        _note(request, db, scope, "branding.update", {"fields": changed})
    return _payload(db, scope)


def _note(request: Request, db: Session, scope: str, action: str, details: dict[str, Any]) -> None:
    record_event_from_request(
        db, request, action=action, resource_type="branding", resource_id=scope, details=details, severity="info"
    )


def _picture(request: Request, kind: str, data: bytes) -> tuple[str, bytes]:
    """Return the uploaded picture as a new PNG, so that nothing else in the file survives."""
    try:
        with Image.open(io.BytesIO(data), formats=_FORMATS) as image:
            if image.width * image.height > MAX_PIXELS:
                raise _problem(request, "image_size", kind)
            picture = ImageOps.exif_transpose(image).convert("RGBA")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow raises many kinds of errors for broken files
        raise _problem(request, "image", kind) from exc
    picture.thumbnail(_IMAGE_SIZE[kind], Image.Resampling.LANCZOS)
    if kind == "icon":
        side = max(picture.size)
        square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        square.paste(picture, ((side - picture.width) // 2, (side - picture.height) // 2))
        picture = square
    out = io.BytesIO()
    picture.save(out, "PNG")
    return "image/png", out.getvalue()


def _font(request: Request, data: bytes) -> tuple[str, bytes]:
    """Return a WOFF2 font after a look at its header. Browsers check the rest before they use a font."""
    if len(data) < 48 or data[:4] != b"wOF2" or int.from_bytes(data[8:12], "big") != len(data):
        raise _problem(request, "font", "font")
    return "font/woff2", data


def _drop_file(db: Session, row: Branding, kind: str) -> None:
    column = FILE_COLUMNS[kind]
    file_id = getattr(row, column)
    if file_id:
        setattr(row, column, None)
        db.query(BrandingFile).filter(BrandingFile.id == file_id).delete(synchronize_session=False)


def _upload(request: Request, db: Session, scope: str, kind: FileKind, upload: UploadFile) -> dict[str, Any]:
    _require_allowed(request, db, scope)
    limit = MAX_FONT_BYTES if kind == "font" else MAX_IMAGE_BYTES
    data = upload.file.read(limit + 1)
    if len(data) > limit:
        raise _problem(request, "font_large" if kind == "font" else "image_large", kind)
    content_type, clean = _font(request, data) if kind == "font" else _picture(request, kind, data)
    person = get_current_owner_id(request)
    row = _row(db, scope)
    _drop_file(db, row, kind)
    file_id = uuid.uuid4().hex
    db.add(BrandingFile(id=file_id, scope=scope, kind=kind, content_type=content_type, data=clean))
    setattr(row, FILE_COLUMNS[kind], file_id)
    if kind == "font":
        row.font = OWN_FONT
    row.updated_by = person
    db.commit()
    _note(request, db, scope, "branding.upload", {"kind": kind, "bytes": len(clean)})
    return _payload(db, scope)


def _remove(request: Request, db: Session, scope: str, kind: FileKind) -> dict[str, Any]:
    _require_allowed(request, db, scope)
    row = db.get(Branding, scope)
    if row is not None and getattr(row, FILE_COLUMNS[kind]):
        _drop_file(db, row, kind)
        if kind == "font" and row.font == OWN_FONT:
            row.font = None
        db.commit()
        _note(request, db, scope, "branding.remove", {"kind": kind})
    return _payload(db, scope)


def _preview(request: Request, db: Session, scope: str, body: BrandingUpdate) -> dict[str, Any]:
    """Return the style of a look that is not saved."""
    base = Look() if scope == INSTANCE else look_of(db.get(Branding, INSTANCE))
    stored = look_of(db.get(Branding, scope))
    values = _clean(request, body, base, has_font=bool(stored.font_id))
    look = Look(**values, font_id=stored.font_id).over(base)  # type: ignore[arg-type]
    return style_parts(look)


@router.get("/branding")
def get_my_look(request: Request, db: DbSession) -> dict[str, Any]:
    """Return name, logo and colours for the signed-in person; ``null`` where the built-in look applies.

    The app names the Tribe on its screens in the header ``X-DocuElevate-Tribe``. A Tribe the person does not belong
    to counts as none.
    """
    owner_id = get_current_owner_id(request)
    if not owner_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    brand = load_brand(db, owner_id=owner_id, request=request)
    return {"name": brand.name if brand.named else None, "logo_url": brand.logo_url, "colors": brand.app_colors}


@router.get("/admin/branding")
def get_instance_branding(scope: AdminScope, db: DbSession) -> dict[str, Any]:
    """Return the look of the instance and what Tribes may do."""
    return _payload(db, scope)


@router.put("/admin/branding")
def save_instance_branding(request: Request, scope: AdminScope, body: BrandingUpdate, db: DbSession) -> dict[str, Any]:
    """Save the look of the instance."""
    return _save(request, db, scope, body)


@router.post("/admin/branding/preview")
def preview_instance_branding(
    request: Request, scope: AdminScope, body: BrandingUpdate, db: DbSession
) -> dict[str, Any]:
    """Return the style of a look for the instance without saving it."""
    return _preview(request, db, scope, body)


@router.post("/admin/branding/files/{kind}")
def upload_instance_file(
    request: Request, scope: AdminScope, kind: FileKind, db: DbSession, file: Annotated[UploadFile, File()]
) -> dict[str, Any]:
    """Store a logo, icon or font of the instance."""
    return _upload(request, db, scope, kind, file)


@router.delete("/admin/branding/files/{kind}")
def remove_instance_file(request: Request, scope: AdminScope, kind: FileKind, db: DbSession) -> dict[str, Any]:
    """Remove a logo, icon or font of the instance."""
    return _remove(request, db, scope, kind)


@router.get("/tribes/{tribe_id}/branding")
def get_tribe_branding(scope: TribeScope, db: DbSession) -> dict[str, Any]:
    """Return the look of a Tribe and what it takes over from the instance."""
    return _payload(db, scope)


@router.put("/tribes/{tribe_id}/branding")
def save_tribe_branding(request: Request, scope: TribeScope, body: BrandingUpdate, db: DbSession) -> dict[str, Any]:
    """Save the look of a Tribe."""
    return _save(request, db, scope, body)


@router.post("/tribes/{tribe_id}/branding/preview")
def preview_tribe_branding(request: Request, scope: TribeScope, body: BrandingUpdate, db: DbSession) -> dict[str, Any]:
    """Return the style of a look for a Tribe without saving it."""
    return _preview(request, db, scope, body)


@router.post("/tribes/{tribe_id}/branding/files/{kind}")
def upload_tribe_file(
    request: Request, scope: TribeScope, kind: FileKind, db: DbSession, file: Annotated[UploadFile, File()]
) -> dict[str, Any]:
    """Store a logo, icon or font of a Tribe."""
    return _upload(request, db, scope, kind, file)


@router.delete("/tribes/{tribe_id}/branding/files/{kind}")
def remove_tribe_file(request: Request, scope: TribeScope, kind: FileKind, db: DbSession) -> dict[str, Any]:
    """Remove a logo, icon or font of a Tribe."""
    return _remove(request, db, scope, kind)

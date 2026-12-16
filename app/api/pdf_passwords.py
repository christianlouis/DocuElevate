"""Manage the signed-in account's encrypted PDF passwords. No secret response fields."""

from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.models import PdfPassword
from app.services.account_lifecycle_lock import account_lifecycle_lock
from app.utils.encryption import encrypt_value, is_encrypted, is_encryption_available
from app.utils.i18n import DEFAULT_LANGUAGE, detect_language, get_language_info, translate
from app.utils.pdf_unlock import saved_passwords
from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/pdf-passwords", tags=["PDF passwords"])
DbSession = Annotated[Session, Depends(get_db)]


class RenamePassword(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    label: str = Field(min_length=1, max_length=120)


class CreatePassword(RenamePassword):
    password: SecretStr = Field(min_length=1, max_length=256)


def _schema(model: type[RenamePassword]) -> dict[str, Any]:
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": model.model_json_schema()}}}}


def _locale(request: Request) -> str:
    language = get_language_info(detect_language(request))
    return language["code"] if language else DEFAULT_LANGUAGE


def password_owner(request: Request) -> str:
    if not settings.multi_user_enabled:
        return SINGLE_USER_PRIVACY_OWNER
    owner = get_current_owner_id(request)
    if not owner or owner == "anonymous":
        raise HTTPException(401, translate("pdf_unlock.sign_in", _locale(request)))
    return owner


def _label(value: str, locale: str) -> str:
    if not value.strip() or len(value) > 120 or not value.isprintable():
        raise HTTPException(422, translate("pdf_passwords.invalid_label", locale))
    return value.strip()


def password_write_lock(db: Session, owner: str):
    # Separate from the shared lifecycle lock held for this HTTP request. This
    # covers the count and commit even for simultaneous first inserts on SQLite.
    return account_lifecycle_lock(db, "pdf-passwords\0" + owner, exclusive=True)


def prepare_password(db: Session, owner: str, label: str, password: SecretStr, locale: str) -> PdfPassword:
    """Check under password_write_lock. Attach only when the caller can commit."""
    label = _label(label, locale)
    if not is_encryption_available():
        raise HTTPException(409, translate("pdf_passwords.encryption_unavailable", locale))
    owned = db.query(PdfPassword.id).filter_by(owner_id=owner)
    if owned.filter_by(label=label).first():
        raise HTTPException(409, translate("pdf_passwords.duplicate", locale))
    if owned.count() >= 25:
        raise HTTPException(409, translate("pdf_passwords.limit", locale))
    raw = password.get_secret_value()
    if label == raw.strip():
        raise HTTPException(422, translate("pdf_passwords.invalid_label", locale))
    encrypted = encrypt_value(raw)
    # encrypt_value permits plaintext fallback for legacy settings, including
    # values that start with "enc:". Never accept that fallback here.
    if not encrypted or encrypted == raw or not is_encrypted(encrypted):
        raise HTTPException(409, translate("pdf_passwords.encryption_unavailable", locale))
    return PdfPassword(owner_id=owner, label=label, password_encrypted=encrypted)


def owned_password(db: Session, owner: str, password_id: int, locale: str) -> PdfPassword:
    row = None
    if 0 < password_id < 2**63:
        row = db.query(PdfPassword).filter_by(owner_id=owner, id=password_id).one_or_none()
    if not row:
        raise HTTPException(404, translate("pdf_passwords.not_found", locale))
    return row


def _utc(value: datetime | None) -> datetime | None:
    # SQLite drops the timezone from the UTC timestamps on a round trip.
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _public(entry: PdfPassword) -> dict[str, Any]:
    return {
        "id": entry.id,
        "label": entry.label,
        "created_at": _utc(entry.created_at),
        "last_used_at": _utc(entry.last_used_at),
        "use_count": entry.use_count,
    }


def _commit(db: Session, locale: str, entry: PdfPassword | None = None) -> dict[str, Any]:
    try:
        db.flush()
        # Snapshot public fields before commit expires the row. No later refresh by ID alone.
        result = _public(entry) if entry is not None else {}
        db.commit()
        return result
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, translate("pdf_passwords.duplicate", locale)) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, translate("pdf_passwords.error", locale)) from None


@router.get("")
@require_login
def list_passwords(request: Request, response: Response, db: DbSession, labels_only: bool = False) -> list:
    """The data export contains just the labels."""
    response.headers["Cache-Control"] = "no-store"
    owner = password_owner(request)
    if labels_only:
        return [row.label for row in db.query(PdfPassword.label).filter_by(owner_id=owner).order_by(PdfPassword.id)]
    return [_public(row) for row in saved_passwords(db, owner)]


def _create(db: Session, owner: str, body: CreatePassword, locale: str) -> dict[str, Any]:
    with password_write_lock(db, owner):
        entry = prepare_password(db, owner, body.label, body.password, locale)
        db.add(entry)
        return _commit(db, locale, entry)


@router.post("", status_code=201, openapi_extra=_schema(CreatePassword))
@require_login
async def create_password(request: Request, db: DbSession) -> dict[str, Any]:
    locale = _locale(request)
    # Validating the raw body avoids echoing invalid secret fields in FastAPI's 422.
    try:
        body = CreatePassword.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, translate("pdf_unlock.invalid_request", locale)) from None
    return await run_in_threadpool(_create, db, password_owner(request), body, locale)


def _rename(db: Session, owner: str, password_id: int, locale: str, data: bytes) -> dict[str, Any]:
    with password_write_lock(db, owner):
        entry = owned_password(db, owner, password_id, locale)
        try:
            body = RenamePassword.model_validate_json(data)
        except ValidationError:
            raise HTTPException(422, translate("pdf_passwords.invalid_label", locale)) from None
        entry.label = _label(body.label, locale)
        return _commit(db, locale, entry)


@router.patch("/{password_id}", openapi_extra=_schema(RenamePassword))
@require_login
async def rename_password(request: Request, password_id: int, db: DbSession) -> dict[str, Any]:
    return await run_in_threadpool(
        _rename, db, password_owner(request), password_id, _locale(request), await request.body()
    )


@router.delete("/{password_id}", status_code=204)
@require_login
def delete_password(request: Request, password_id: int, db: DbSession) -> Response:
    locale = _locale(request)
    owner = password_owner(request)
    with password_write_lock(db, owner):
        db.delete(owned_password(db, owner, password_id, locale))
        _commit(db, locale)
    return Response(status_code=204)

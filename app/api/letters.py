"""Send documents as printed letters or by e-mail: the access to the letter service, preparing, confirming and following a letter."""

import json
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord, SentLetter
from app.services import address_book, letter_requests, letters
from app.services.letter_pdf import Address, LetterError
from app.services.letterxpress import MAIL_ONLY, PRINT
from app.utils.audit_service import record_event_from_request
from app.utils.i18n import detect_language, translate
from app.utils.token_scopes import is_limited_token
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, get_file_role

router = APIRouter(tags=["letters"])
DbSession = Annotated[Session, Depends(get_db)]

Line = Annotated[str, Field(max_length=80)]
#: One plain address. ``;`` and ``:`` would have a meaning for the letter service.
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z0-9-]{2,63}")


class _Text(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    @field_validator("*")
    @classmethod
    def _printable(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.isprintable():
            raise ValueError("Only one line of text")
        return value


class Sender(_Text):
    """Where a letter comes from. The Deutsche Post needs a German address here."""

    name: Line = Field(min_length=1)
    street: Line = Field(min_length=1)
    zip: str = Field(pattern=r"^\d{5}$")
    city: Line = Field(min_length=1)


class Recipient(_Text):
    """Where a letter goes. ``country`` stays empty for Germany."""

    name: Line = Field(min_length=1)
    extra: Line = ""
    street: Line = Field(min_length=1)
    zip: str = Field(default="", max_length=12)
    city: Line = Field(min_length=1)
    country: Line = ""


class AccountBody(BaseModel):
    """Access to LetterXpress. Leave ``apikey`` out to keep the stored one."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(min_length=1, max_length=200)
    apikey: SecretStr | None = Field(default=None, max_length=300)
    sender: Sender
    live: bool = Field(default=False, description="False: the service checks letters but prints nothing")


class LetterBody(_Text):
    """One letter: who gets it and how it goes out."""

    delivery: str = Field(
        default=PRINT,
        pattern="^(print|maildirect|mailsecure|mailplus)$",
        description="maildirect: only by e-mail, mailsecure: printed if the e-mail cannot be delivered, mailplus: both",
    )
    recipient: Recipient | None = Field(default=None, description="Needed unless delivery is maildirect")
    email: str = Field(default="", max_length=254, description="Who gets the e-mail")
    attachment: str = Field(default="", max_length=100, description="Name of the PDF in the e-mail, or its title")
    cover: bool = Field(default=True, description="Put a sheet with the address in front")
    color: bool = False
    duplex: bool = False
    registered: str = Field(default="", pattern="^(drop|hand)?$", description="drop: Einwurf, hand: against signature")


def _owner(request: Request) -> str:
    if is_limited_token(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Letters cost money and need a full sign-in")
    return get_current_owner_id(request) or "default"


def _refused(request: Request, exc: LetterError) -> HTTPException:
    code = status.HTTP_502_BAD_GATEWAY if exc.key in ("unreachable", "busy") else status.HTTP_409_CONFLICT
    return HTTPException(code, translate(f"letters.error_{exc.key}", detect_language(request), **exc.params))


def own_document(request: Request, db: Session, file_id: int) -> FileRecord:
    """Return the document, or raise 404 for a stranger and 403 for somebody who may only read it."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    role = get_file_role(record, get_current_owner_id(request), db) if record else None
    if record is None or role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can send a document as a letter")
    return record


def _own_letter(db: Session, owner_id: str, letter_id: int) -> SentLetter:
    row = db.query(SentLetter).filter_by(id=letter_id, owner_id=owner_id).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Letter not found")
    return row


def _audit(db: Session, request: Request, action: str, letter: SentLetter) -> None:
    record_event_from_request(
        db,
        request,
        action=action,
        resource_type="file",
        resource_id=str(letter.file_id),
        details={
            "letter": letter.id,
            "status": letter.status,
            "test": letter.is_test,
            "delivery": letter.delivery,
            "cents": letter.quoted_cents,
        },
    )


def after_sending(db: Session, request: Request, owner: str, letter: SentLetter) -> None:
    """Remember the address a letter went to, and record that it was sent. Commits."""
    recipient = json.loads(str(letter.options)).get("recipient") or {}
    if recipient.get("name") and letter.status != "failed":
        address_book.keep(db, owner, recipient)
    db.commit()
    _audit(db, request, "letter_sent", letter)


@router.get("/letters/account", summary="Access to the letter service")
@require_login
def get_account(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the settings without the key. ``balance_cents`` is empty when the service does not answer."""
    account = letters.account_of(db, _owner(request))
    view = letters.account_view(account)
    if account is not None:
        try:
            view["balance_cents"] = letters.balance_of(account)
        except LetterError as exc:
            view["balance_cents"] = None
            view["problem"] = translate(f"letters.error_{exc.key}", detect_language(request))
    return view


@router.put("/letters/account", summary="Connect LetterXpress")
@require_login
def put_account(request: Request, body: AccountBody, db: DbSession) -> dict[str, Any]:
    """Check the access at the service and store it, the key encrypted."""
    owner = _owner(request)
    key = body.apikey.get_secret_value().strip() if body.apikey else None
    sender = Address(**body.sender.model_dump())
    try:
        balance = letters.save_account(db, owner, sender, body.username.strip(), key, body.live)
    except LetterError as exc:
        raise _refused(request, exc) from exc
    return {**letters.account_view(letters.account_of(db, owner)), "balance_cents": balance}


@router.delete("/letters/account", summary="Disconnect the letter service")
@require_login
def delete_account(request: Request, db: DbSession) -> dict[str, Any]:
    """Delete the access. The list of letters stays; their state is no longer updated."""
    account = letters.account_of(db, _owner(request))
    if account is not None:
        db.delete(account)
        db.commit()
    return {"connected": False}


@router.get("/letters", summary="Letters sent so far")
@require_login
def list_letters(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return the newest 100 letters."""
    return letters.letters_of(db, _owner(request))


@router.post("/files/{file_id}/letters", status_code=status.HTTP_201_CREATED, summary="Prepare a letter")
@require_login
def prepare_letter(request: Request, file_id: int, body: LetterBody, db: DbSession) -> dict[str, Any]:
    """Return a picture of the first page, the number of sheets and the price. Nothing is sent.

    ``POST /api/letters/{id}/send`` sends exactly this letter, within one hour.
    """
    owner = _owner(request)
    record = own_document(request, db, file_id)
    if body.delivery != PRINT and not _EMAIL.fullmatch(body.email):
        raise _refused(request, LetterError("email"))
    recipient = Address(**body.recipient.model_dump()) if body.recipient and body.delivery != MAIL_ONLY else None
    if recipient is None and body.delivery != MAIL_ONLY:
        raise _refused(request, LetterError("recipient"))
    if recipient and not recipient.country and not (len(recipient.zip) == 5 and recipient.zip.isdigit()):
        raise _refused(request, LetterError("zip"))
    try:
        return letters.prepare(
            db,
            owner,
            record,
            recipient,
            cover=body.cover,
            color=body.color,
            duplex=body.duplex,
            registered=body.registered,
            delivery=body.delivery,
            email=body.email if body.delivery != PRINT else "",
            attachment=body.attachment,
        )
    except LetterError as exc:
        # The usual reason here is that SMART@MAIL was never set up at the service.
        by_mail = exc.key == "refused" and body.delivery != PRINT
        raise _refused(request, LetterError("mail_refused") if by_mail else exc) from exc


@router.post("/letters/{letter_id}/send", summary="Send a prepared letter")
@require_login
def send_letter(request: Request, letter_id: int, db: DbSession) -> dict[str, Any]:
    """Hand the letter over to be printed and posted. This costs money and works once per prepared letter.

    ``status`` is ``unclear`` when the service did not answer. Do not send again then: the state follows by itself.
    """
    owner = _owner(request)
    letter = _own_letter(db, owner, letter_id)
    record = own_document(request, db, int(letter.file_id)) if letter.file_id else None
    try:
        letters.send(db, owner, letter, record)
    except LetterError as exc:
        by_mail = exc.key == "refused" and letter.delivery != PRINT
        raise _refused(request, LetterError("mail_refused") if by_mail else exc) from exc
    if letter.status not in ("failed", "cancelled"):
        letter_requests.settle_sent(db, owner, int(letter.file_id) if letter.file_id else None)
    after_sending(db, request, owner, letter)
    return letters.letter_view(letter)


@router.post("/letters/{letter_id}/cancel", summary="Take a letter back")
@require_login
def cancel_letter(request: Request, letter_id: int, db: DbSession) -> dict[str, Any]:
    """Take a letter back. LetterXpress allows it for 15 minutes."""
    owner = _owner(request)
    letter = _own_letter(db, owner, letter_id)
    try:
        letters.cancel(db, owner, letter)
    except LetterError as exc:
        raise _refused(request, exc) from exc
    _audit(db, request, "letter_cancelled", letter)
    return letters.letter_view(letter)

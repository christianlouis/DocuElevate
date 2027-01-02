"""Write a letter, about a document or contract (#1943) or about anything (#2057): start, change, look at it, file it.

Only the author sees a draft, also within a Tribe. AI writes the text of a free reply, only when asked. Nothing is sent from here.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy.orm import Session

from app.api.letters import own_document
from app.auth import require_login
from app.database import get_db
from app.models import Contract, FileRecord, LetterDraft
from app.services import letter_requests
from app.services import letters as post
from app.services import reply_drafts as service
from app.services.letter_enclosures import MAX_TITLE, MOST
from app.services.letter_fonts import OWN_FONT
from app.services.letter_layout import LOOKS, look_of, page_count, page_image
from app.services.letter_pdf import Address, LetterError
from app.services.reply_letter import LETTER, REPLY
from app.utils import asked_documents, reply_ai
from app.utils.i18n import detect_language, translate
from app.utils.token_scopes import is_limited_token
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["reply drafts"])
DbSession = Annotated[Session, Depends(get_db)]

Line = Annotated[str, Field(max_length=80)]


class _Lines(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    @field_validator("name", "extra", "street", "zip", "city", "country", check_fields=False)
    @classmethod
    def _printable(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Only one line of text")
        return value


class OwnAddress(_Lines):
    """The person's own address. Parts may stay empty; the letter shows them as gaps."""

    name: Line = ""
    extra: Line = Field(default="", description="Below the name, for example an office")
    street: Line = ""
    zip: str = Field(default="", pattern=r"^(\d{5})?$")
    city: Line = ""


class PartyAddress(_Lines):
    """The address of the other side. ``country`` stays empty for Germany."""

    name: Line = ""
    extra: Line = ""
    street: Line = ""
    zip: str = Field(default="", max_length=12)
    city: Line = ""
    country: Line = ""


class NewDraft(BaseModel):
    """What to write: about a letter or about a contract. ``letter`` is about neither."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["cancellation", "objection", "reply", "letter"]
    file_id: int | None = None
    contract_id: int | None = None

    @model_validator(mode="after")
    def _one_source(self) -> NewDraft:
        if self.kind == "letter":
            if self.file_id is not None or self.contract_id is not None:
                raise ValueError("A free letter belongs to no document; use reply")
            return self
        if (self.file_id is None) == (self.contract_id is None):
            raise ValueError("Give either file_id or contract_id")
        if self.contract_id is not None and self.kind != "cancellation":
            raise ValueError("Only a cancellation starts at a contract")
        return self


class EnclosureBody(BaseModel):
    """A document that goes out behind the letter."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    file_id: int
    title: str | None = Field(default=None, max_length=MAX_TITLE, description="Its name in the letter")

    @field_validator("title")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        if value is not None and not value.isprintable():
            raise ValueError("Only one line of text")
        return value


LookName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class LookBody(BaseModel):
    """A template and what differs from it. Without a choice the one of the template counts."""

    model_config = ConfigDict(extra="forbid")

    template: str = "modern"
    name: LookName | None = Field(default=None, description="The name of an own template")
    layout: str | None = None
    colour: str | None = Field(default=None, description="A name from the list or #rrggbb")
    font: str | None = None
    info: Literal["block", "line"] | None = None
    justify: bool | None = None

    @field_validator("template", "layout", "font")
    @classmethod
    def _known(cls, value: str | None, info: Any) -> str | None:
        own = info.field_name == "font" and OWN_FONT.fullmatch(value or "")
        if value is not None and not own and value not in LOOKS[f"{info.field_name}s"]:
            raise ValueError("Unknown choice")
        return value

    @field_validator("colour")
    @classmethod
    def _colour(cls, value: str | None) -> str | None:
        value = value.lower() if value else None
        if value is not None and look_of({"colour": value})["colour"] != value:
            raise ValueError("Unknown colour")
        return value

    @field_validator("name")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        if value is not None and not value.isprintable():
            raise ValueError("Only one line of text")
        return value


class DraftBody(BaseModel):
    """What may be changed. Only the fields that are sent change."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    recipient: PartyAddress | None = None
    sender_id: int | None = Field(default=None, description="Write as this sender: address, contact, closing and look")
    sender: OwnAddress | None = None
    number: Line | None = Field(default=None, description="Empty: write without a number")
    number_label: str | None = Field(default=None, min_length=1, max_length=40)
    end: dt.date | None = Field(default=None, description="Null: at the next possible date")
    notice_day: dt.date | None = None
    word: Literal["Widerspruch", "Einspruch"] | None = None
    subject: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=20_000)
    closing: str | None = Field(default=None, min_length=1, max_length=80, description="The words above the signature")
    look: LookBody | None = Field(default=None, description="How the letter looks")
    signature: Literal["none", "picture", "space"] | None = Field(
        default=None, description="Above the typed name: nothing, the own picture, or room to sign by hand"
    )
    enclosures: list[EnclosureBody] | None = Field(
        default=None, max_length=MOST, description="The documents behind the letter, in their order"
    )
    reset: bool = Field(default=False, description="Go back to the text of the template")
    undo: bool = Field(default=False, description="Go back to the text before the last one of the AI")

    @field_validator("enclosures")
    @classmethod
    def _each_once(cls, value: list[EnclosureBody] | None) -> list[EnclosureBody] | None:
        if value and len({one.file_id for one in value}) < len(value):
            raise ValueError("Each document only once")
        return value

    @field_validator("subject", "body", mode="before")
    @classmethod
    def _pasted(cls, value: Any) -> Any:
        """Take out what word processors put into copied text and nobody sees."""
        if isinstance(value, str):
            value = value.replace("\u00a0", " ").replace("\u202f", " ").replace("\u00ad", "").replace("\u200b", "")
        return value

    @field_validator("number", "number_label", "subject", "closing")
    @classmethod
    def _one_line(cls, value: str | None) -> str | None:
        if value is not None and not value.isprintable():
            raise ValueError("Only one line of text")
        return value.strip() if value is not None else None

    @field_validator("body")
    @classmethod
    def _plain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.replace("\r\n", "\n").replace("\t", " ")
        if not value.replace("\n", "").isprintable():
            raise ValueError("Only plain text")
        return value


class Notes(BaseModel):
    """What the reply has to say, in the person's words."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    notes: str = Field(min_length=3, max_length=2000)
    tone: Literal["plain", "warm", "firm"] = Field(default="plain", description="Only for a letter about anything")
    language: Literal["de", "en"] = Field(default="de", description="Only for a letter about anything")


def author(request: Request) -> str:
    """Return who writes. An access token with limited scopes was not made for writing letters."""
    if is_limited_token(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Drafts of letters need a full sign-in")
    return get_current_owner_id(request) or "default"


def own_draft(request: Request, db: Session, draft_id: int) -> LetterDraft:
    """Return a draft of the caller, or raise 404."""
    draft = db.query(LetterDraft).filter_by(id=draft_id, owner_id=author(request)).one_or_none()
    if draft is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found")
    return draft


def own_contract(request: Request, db: Session, contract_id: int) -> Contract:
    """Return a contract of the caller, or raise 404."""
    owner_id = get_current_owner_id(request)
    owned = Contract.owner_id.is_(None) if owner_id is None else Contract.owner_id == owner_id
    contract = db.query(Contract).filter(Contract.id == contract_id, owned).first()
    if contract is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contract not found")
    return contract


def draft_to_dict(db: Session, draft: LetterDraft) -> dict[str, Any]:
    """Return a draft with its gaps and the source of each value."""
    content = service.content_of(draft)
    return {
        "id": draft.id,
        "kind": draft.kind,
        "file_id": draft.file_id,
        "contract_id": draft.contract_id,
        "filed_file_id": draft.filed_file_id,
        "filed": draft.filed_at is not None,
        "gaps": service.gaps_of(db, draft, content),
        **content,
    }


def refused(request: Request, exc: service.ReplyError | LetterError) -> HTTPException:
    """Return what the person reads when a letter cannot be changed, shown or filed."""
    area = "letters" if isinstance(exc, LetterError) else "reply"
    params = exc.params if isinstance(exc, LetterError) else {}
    text = translate(f"{area}.error_{exc.key}", detect_language(request), **params)
    return HTTPException(status.HTTP_409_CONFLICT, text)


@router.get("/reply-drafts", summary="Letters not filed yet")
@require_login
def list_drafts(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return the caller's open drafts, the one changed last first."""
    rows = (
        db.query(LetterDraft)
        .filter(LetterDraft.owner_id == author(request), LetterDraft.filed_at.is_(None))
        .order_by(LetterDraft.updated_at.desc(), LetterDraft.id.desc())
        .limit(100)
    )
    return [draft_to_dict(db, row) for row in rows]


@router.post("/reply-drafts", status_code=status.HTTP_201_CREATED, summary="Write a letter")
@require_login
def create_draft(request: Request, body: NewDraft, db: DbSession) -> dict[str, Any]:
    """Fill in the template from the contract, the letter and the account.

    An open draft of the same kind for the same letter or contract is returned instead of a second one.
    """
    owner = author(request)
    if body.kind == LETTER:
        draft = service.create_letter(db, owner)
        db.commit()
        return draft_to_dict(db, draft)
    record: FileRecord | None = own_document(request, db, body.file_id) if body.file_id is not None else None
    contract = own_contract(request, db, body.contract_id) if body.contract_id is not None else None
    draft = service.create(db, owner, body.kind, record=record, contract=contract)
    db.commit()
    return draft_to_dict(db, draft)


@router.get("/reply-drafts/{draft_id}", summary="One draft")
@require_login
def get_draft(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Return one draft of the caller."""
    return draft_to_dict(db, own_draft(request, db, draft_id))


@router.get(
    "/reply-drafts/{draft_id}/pages/{page}",
    summary="One page as it will be printed",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
@require_login
def draft_page_image(request: Request, draft_id: int, page: int, db: DbSession) -> Response:
    """Return a picture of a page of the letter, without its enclosures. ``X-Pages`` tells how many there are."""
    draft = own_draft(request, db, draft_id)
    try:
        pdf = service.pdf_of(db, draft)
        pages = page_count(pdf)
        if not 1 <= page <= pages:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such page")
        image = page_image(pdf, page)
    except LetterError as exc:
        raise refused(request, exc) from exc
    return Response(image, media_type="image/png", headers={"X-Pages": str(pages), "Cache-Control": "no-store"})


@router.get(
    "/reply-drafts/{draft_id}/pdf",
    summary="The letter as a PDF",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
@require_login
def draft_pdf(request: Request, draft_id: int, db: DbSession) -> Response:
    """Return the letter with its enclosures, for a look in the PDF viewer. Gaps are marked, and nothing is filed."""
    draft = own_draft(request, db, draft_id)
    try:
        pdf = service.printed(db, draft)
    except LetterError as exc:
        raise refused(request, exc) from exc
    headers = {"Content-Disposition": 'inline; filename="letter.pdf"', "Cache-Control": "no-store"}
    return Response(pdf, media_type="application/pdf", headers=headers)


@router.get("/reply-drafts/{draft_id}/price", summary="What an ordinary letter would cost")
@require_login
def draft_price(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Ask the letter service for the price as an ordinary letter: black and white, printed on one side.

    Only the number of pages is sent. The price for sending follows on the page where the letter is confirmed.
    """
    draft = own_draft(request, db, draft_id)
    try:
        abroad = bool(service.content_of(draft)["recipient"].get("country"))
        return post.ordinary_price(db, str(draft.owner_id), page_count(service.printed(db, draft)), abroad=abroad)
    except LetterError as exc:
        raise refused(request, exc) from exc


@router.patch("/reply-drafts/{draft_id}", summary="Change a draft")
@require_login
def change_draft(request: Request, draft_id: int, body: DraftBody, db: DbSession) -> dict[str, Any]:
    """Change details or text. An address is also kept for the next letter."""
    draft = own_draft(request, db, draft_id)
    values = body.model_dump(mode="json", exclude_unset=True)
    nullable = ("end", "notice_day")
    values = {key: value for key, value in values.items() if value is not None or key in nullable}
    for one in values.get("enclosures", []):
        own_document(request, db, one["file_id"])
    try:
        service.change(db, draft, values)
    except (service.ReplyError, LetterError) as exc:
        raise refused(request, exc) from exc
    db.commit()
    return draft_to_dict(db, draft)


@router.post("/reply-drafts/{draft_id}/write", summary="Let the AI write a free reply or letter")
@require_login
def write_draft(request: Request, draft_id: int, body: Notes, db: DbSession) -> dict[str, Any]:
    """Write the text from the notes and, for a reply, from the letter it answers. The text before it is kept, and nothing is filed or sent."""
    draft = own_draft(request, db, draft_id)
    if draft.filed_at is not None:
        raise refused(request, service.ReplyError("filed"))
    record = own_document(request, db, int(draft.file_id)) if draft.kind == REPLY and draft.file_id else None
    free, owner_id = draft.kind == LETTER, author(request)
    if not (reply_ai.possible_letter(db, owner_id) if free else reply_ai.possible(db, record)):
        raise refused(request, service.ReplyError("ai_off"))
    content = service.content_of(draft)
    parts: tuple[dict[str, str], list[str]] | None = None
    try:
        if free:
            parts = reply_ai.write_letter(db, owner_id, content, body.notes, body.tone, body.language)
        elif record is not None and (text := reply_ai.write(db, record, Address(**content["sender"]), body.notes)):
            parts = {"body": text[0]}, text[1]
    except Exception as exc:  # noqa: BLE001 - whatever the provider raises, the draft stays as it was
        logger.warning("No reply written for draft %s (%s)", draft_id, type(exc).__name__)
    if parts is None:
        raise refused(request, service.ReplyError("ai_failed"))
    db.expire_all()
    draft = own_draft(request, db, draft_id)  # it may have been changed, filed or deleted in the meantime
    try:
        service.replace_text(db, draft, parts[0], by_ai=True, notes=body.notes, check=parts[1])
    except service.ReplyError as exc:
        raise refused(request, exc) from exc
    db.commit()
    return draft_to_dict(db, draft)


@router.post("/reply-drafts/{draft_id}/asked", summary="Find the documents the letter asks for")
@require_login
def find_asked(request: Request, draft_id: int, db: DbSession, again: bool = False) -> dict[str, Any]:
    """Let the AI read which documents the answered letter asks for, and search the caller's own documents for them.

    With ``again`` only the search runs once more, without AI, for example after a missing document was uploaded.
    Nothing is put behind the letter; that is up to the person.
    """
    draft = own_draft(request, db, draft_id)
    if draft.filed_at is not None:
        raise refused(request, service.ReplyError("filed"))
    if draft.kind != REPLY or not draft.file_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a reply answers a letter")
    record = own_document(request, db, int(draft.file_id))
    content = service.content_of(draft)
    asked = content.get("asked") if again else None
    if asked is None:
        if not reply_ai.possible(db, record):
            raise refused(request, service.ReplyError("ai_off"))
        try:
            asked = asked_documents.read(db, record, Address(**content["sender"]))
        except Exception as exc:  # noqa: BLE001 - whatever the provider raises, the draft stays as it was
            logger.warning("Requested documents not read for draft %s (%s)", draft_id, type(exc).__name__)
        if asked is None:
            raise refused(request, service.ReplyError("asked_failed"))
    db.expire_all()
    draft = own_draft(request, db, draft_id)  # it may have been changed, filed or deleted in the meantime
    found = asked_documents.search(db, request, author(request), asked, int(record.id))
    try:
        service.keep_asked(db, draft, found)
    except service.ReplyError as exc:
        raise refused(request, exc) from exc
    db.commit()
    return draft_to_dict(db, draft)


@router.delete("/reply-drafts/{draft_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Throw a draft away")
@require_login
def delete_draft(request: Request, draft_id: int, db: DbSession) -> None:
    """Delete a draft that is not filed. A filed letter is a document and is deleted like one."""
    draft = own_draft(request, db, draft_id)
    if draft.filed_at is not None:
        raise refused(request, service.ReplyError("filed"))
    letter_requests.settle(db, draft)
    db.delete(draft)
    db.commit()


@router.post("/reply-drafts/{draft_id}/file", summary="File a draft as a PDF")
@require_login
def file_draft(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Make a document out of the draft, in the matter of the letter it answers. Nothing is sent."""
    draft = own_draft(request, db, draft_id)
    try:
        record = service.file_draft(db, draft)
    except (service.ReplyError, LetterError) as exc:
        raise refused(request, exc) from exc
    return {"file_id": record.id, "title": record.document_title}


@router.get("/letters/address", summary="Own address for letters")
@require_login
def get_own_address(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the caller's address and where it comes from."""
    address, source = service.own_address(db, author(request))
    return {"address": {key: address[key] for key in ("name", "street", "zip", "city")}, "source": source}


@router.put("/letters/address", summary="Set the own address for letters")
@require_login
def put_own_address(request: Request, body: OwnAddress, db: DbSession) -> dict[str, Any]:
    """Keep the address for all further letters. Drafts that exist already keep theirs."""
    service.keep_sender(db, author(request), body.model_dump(exclude_unset=True))
    db.commit()
    return get_own_address(request, db)

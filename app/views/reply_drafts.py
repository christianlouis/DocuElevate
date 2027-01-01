"""Pages for own letters (#1943): what to write about a letter, the open drafts, and one draft as it will be printed."""

import datetime as dt
import hashlib
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.letters import own_document
from app.api.reply_drafts import author, own_draft
from app.database import get_db
from app.models import Contract, FileRecord, LetterDraft
from app.services import (
    address_check,
    cancellations,
    letter_enclosures,
    letter_fonts,
    letter_looks,
    letter_proofs,
    letter_proxy,
    letter_requests,
    letter_senders,
    letter_texts,
    matters,
    signature,
    signed_letter,
)
from app.services import reply_drafts as service
from app.services.letter_layout import LOOKS, look_of, page_count
from app.services.letter_pdf import LetterError
from app.services.letter_text import blocks, pieces
from app.services.letters import account_of, sent_as
from app.services.reply_letter import (
    CANCELLATION,
    LETTER,
    OBJECTION,
    REPLY,
    capacity,
    closing_of,
    day_text,
    look_in,
    marked,
)
from app.utils import asked_documents, reply_ai
from app.utils import letter_reading as reading
from app.utils.attention_items import document_name
from app.utils.fact_reminders import instance_now
from app.utils.i18n import detect_language, format_date, translate
from app.utils.ui_interface import NEXT, resolve_interface, show_new_page
from app.utils.user_scope import apply_owner_filter
from app.views.base import APIRouter, render_next_page, require_login

router = APIRouter()

#: These pages exist in the new interface only. Where it is switched off, the list of letters appears instead.
CLASSIC_PATH = "/files?ui=classic"


def _source_text(
    db: Session, request: Request, content: dict[str, Any], name: str, contract: Contract | None
) -> dict[str, Any]:
    """Return where a value comes from, with a link when it stands in a letter."""
    language = detect_language(request)
    source = content["sources"].get(name, "none")
    if source == "letter" and (file_id := content["sources"].get(f"{name}_file")):
        record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
        if record is not None:
            day = matters.letter_day(record)
            shown = {"title": document_name(record), "date": format_date(day, language) if day else ""}
            return {"text": translate("reply.from_letter", language, **shown), "file_id": int(record.id)}
    if source == "contract" and contract is None:
        source = "none"
    return {"text": translate(f"reply.from_{source}", language), "file_id": None}


def _pages(db: Session, draft: LetterDraft, content: dict[str, Any]) -> tuple[int, str]:
    """Return the number of pages and a key for their look. Without pages the letter cannot be drawn, only its text."""
    try:
        pdf = service.pdf_of(db, draft, content)
        return page_count(pdf), hashlib.sha256(pdf).hexdigest()[:12]
    except LetterError:
        return 0, ""


def _gallery(db: Session, owner: str) -> list[dict[str, Any]]:
    """Return the cards of the gallery: the person's own templates first."""
    own = [{**one, "mood": "own"} for one in letter_looks.own_looks(db, owner)]
    known = [
        {"id": None, "name": "", "look": look_of({"template": name}), "mood": template["mood"]}
        for name, template in LOOKS["templates"].items()
    ]
    return [{**one, "picture": letter_looks.picture_url(one["look"])} for one in own + known]


def _signed(draft: LetterDraft) -> dict[str, Any] | None:
    """Return who signed the letter, with the time as a time."""
    report = signed_letter.report_of(draft)
    if report is not None:
        for one in report["signers"]:
            one["time"] = instance_now(dt.datetime.fromisoformat(one["time"])) if one["time"] else None
    return report


def _draft_context(request: Request, db: Session, draft: LetterDraft) -> dict[str, Any]:
    content = service.content_of(draft)
    contract = db.get(Contract, draft.contract_id) if draft.contract_id else None
    letter = db.get(FileRecord, draft.file_id) if draft.file_id else None
    filed = (
        apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == draft.filed_file_id), request).first()
        if draft.filed_file_id
        else None
    )
    note = reading.find_objection_note(str(letter.ocr_text or "")) if letter and draft.kind == OBJECTION else ""
    names = ["recipient", "sender", "number"]
    if draft.kind != LETTER:
        names.append("end" if draft.kind == CANCELLATION else "notice_day")
    language = detect_language(request)
    until = service.deadline(db, draft)
    pages, print_key = _pages(db, draft, content)
    gallery = _gallery(db, str(draft.owner_id)) if draft.filed_at is None else []
    return {
        "draft": draft,
        "content": content,
        "wish": letter_requests.wish_of(draft),
        "gaps": service.gaps_of(db, draft, content),
        "enclosures": content.get("enclosures") or [],
        "asked": asked_documents.shown(
            db,
            request,
            str(draft.owner_id),
            content["asked"],
            [one["file_id"] for one in content.get("enclosures") or []],
        )
        if draft.filed_at is None and content.get("asked") is not None
        else None,
        "lost_enclosures": letter_enclosures.lost(db, str(draft.owner_id), content.get("enclosures") or []),
        "proof": letter_proxy.state(
            letter_senders.find(db, str(draft.owner_id), content.get("sender_id")) if draft.filed_at is None else None,
            content,
        ),
        "behalf": letter_proxy.line_of(content),
        "capacity": capacity(content),
        "shows_price": account_of(db, str(draft.owner_id)) is not None,
        "days": {name: dt.date.fromisoformat(content[name]) for name in ("end", "notice_day") if content.get(name)},
        "blocks": blocks(content["body"], marked(content)),
        "subject": pieces(content["subject"]),
        "closing": closing_of(content),
        "look": look_in(content),
        "looks": LOOKS,
        "look_picture": letter_looks.picture_url(look_in(content)),
        "looks_gallery": gallery,
        "own_fonts": letter_fonts.fonts_of(db, str(draft.owner_id)),
        "gallery_has_own": any(one["id"] for one in gallery),
        "senders": letter_senders.senders_of(db, str(draft.owner_id)) if draft.filed_at is None else [],
        "signature": content.get("signature") or signature.NONE,
        "has_signature": signature.exists(db, str(draft.owner_id)),
        "pages": pages,
        # A new address for a new content, so that the browser does not show the picture it already has.
        "print_key": print_key,
        "sent_letters": sent_as(db, str(draft.owner_id), [int(filed.id)]).get(int(filed.id), []) if filed else [],
        "posted_letters": letter_proofs.proofs_of(db, str(draft.owner_id), [int(filed.id)]).get(int(filed.id), [])
        if filed
        else [],
        "written_on": day_text(service.day_of(draft).isoformat()),
        "sources": {name: _source_text(db, request, content, name, contract) for name in names},
        "labels": {OBJECTION: reading.OBJECTION_LABELS, CANCELLATION: reading.CANCELLATION_LABELS}.get(
            str(draft.kind), tuple(dict.fromkeys(reading.OBJECTION_LABELS + reading.CANCELLATION_LABELS))
        ),
        "can_write": draft.filed_at is None
        and (
            reply_ai.possible_letter(db, str(draft.owner_id))
            if draft.kind == LETTER
            else draft.kind == REPLY and reply_ai.possible(db, letter)
        ),
        "texts": letter_texts.texts_of(db, str(draft.owner_id)),
        "check": [value for value in content.get("check") or [] if value in content["body"]],
        "objection_words": reading.WORDS,
        "note": note,
        "only_court": reading.only_court(note),
        "until": {"day": format_date(until[0], language), "state": until[1]} if until else None,
        "way": service.way_of(db, draft),
        "letter": letter,
        "signed": _signed(draft),
        "filed": filed,
        "matter": matters.linked_matter(db, int(filed.id)) if filed is not None else None,
        "today": dt.date.today(),
        "wait_until": dt.date.today() + dt.timedelta(days=matters.WAIT_DAYS),
    }


def _drafts(db: Session, owner: str, file_id: int | None = None) -> list[dict[str, Any]]:
    """Return the open drafts, all of them or those about one letter."""
    query = db.query(LetterDraft).filter(LetterDraft.owner_id == owner, LetterDraft.filed_at.is_(None))
    if file_id is not None:
        query = query.filter(LetterDraft.file_id == file_id)
    rows = query.order_by(LetterDraft.updated_at.desc(), LetterDraft.id.desc()).limit(100)
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "to": content["recipient"]["name"],
            "day": row.updated_at,
            "word": content.get("word"),
            "subject": content["subject"] if row.kind == LETTER else "",
        }
        for row in rows
        for content in [service.content_of(row)]
    ]


def _choice_context(db: Session, owner: str, record: FileRecord) -> dict[str, Any]:
    contract = service.contract_of(db, record)
    text = str(record.ocr_text or "")
    kinds = [REPLY, CANCELLATION, OBJECTION]
    if contract is not None:
        kinds = [CANCELLATION, REPLY, OBJECTION]
    elif reading.is_notice(str(record.document_title or ""), text):
        kinds = [OBJECTION, REPLY, CANCELLATION]
    return {
        "letter": record,
        "title": document_name(record),
        "kinds": kinds,
        "can_write": reply_ai.possible(db, record),
        "drafts": _drafts(db, owner, int(record.id)),
    }


@router.get("/reply-drafts", include_in_schema=False)
@require_login
def drafts_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show the letters the person began and did not file yet."""
    show_new_page(request)
    owner = author(request)
    page = render_next_page(request, "reply_drafts.html", lambda: {"letter": None, "drafts": _drafts(db, owner)}, db)
    return page or RedirectResponse(CLASSIC_PATH, status_code=302)


@router.get("/cancellations", include_in_schema=False)
@require_login
def cancellations_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show every cancellation until its confirmation is there."""
    show_new_page(request)
    owner = author(request)

    def context() -> dict[str, Any]:
        today = dt.date.today()
        return {
            "cancellations": cancellations.overview(db, owner, today),
            "name_of": document_name,
            "today": today,
            "wait_until": today + dt.timedelta(days=cancellations.WAIT_DAYS),
        }

    return render_next_page(request, "cancellations.html", context, db) or RedirectResponse(
        CLASSIC_PATH, status_code=302
    )


@router.get("/files/{file_id}/reply", include_in_schema=False)
@require_login
def choice_page(request: Request, file_id: int, db: Session = Depends(get_db)) -> Response:
    """Let the owner of a letter choose what to write about it."""
    show_new_page(request)
    record, owner = own_document(request, db, file_id), author(request)
    page = render_next_page(request, "reply_drafts.html", lambda: _choice_context(db, owner, record), db)
    return page or RedirectResponse(CLASSIC_PATH, status_code=302)


@router.get("/reply-drafts/{draft_id}", include_in_schema=False)
@require_login
def draft_page(request: Request, draft_id: int, db: Session = Depends(get_db)) -> Response:
    """Show one draft to its author. For everybody else it does not exist."""
    show_new_page(request)
    if resolve_interface(request) != NEXT:
        return RedirectResponse(CLASSIC_PATH, status_code=302)
    draft = own_draft(request, db, draft_id)
    name = "letter_write.html" if draft.kind == LETTER and draft.filed_at is None else "reply_draft.html"

    def context() -> dict[str, Any]:
        return {
            **_draft_context(request, db, draft),
            "address_check": draft.filed_at is None and address_check.enabled(db, author(request)),
        }

    page = render_next_page(request, name, context, db)
    if page is None:
        raise HTTPException(status_code=500, detail="The draft cannot be shown")
    return page

"""What turns an open question into a decision card: what each answer does, what is known, and what helps to decide.

The questions, their answers and the permission check stay in :mod:`app.utils.attention_items`; this only adds words for
a signed-in person. A recommendation always comes with its reason and is only made where something on record supports
it: a missing or doubtful detail, a name on the letter, why a storage refused it, a suspicious sender or the word of the assistant
that asked. For two letters that may belong together it can be the opinion of the AI, which is named as such (see
:mod:`app.utils.matter_ai`). Nothing here calls the AI, and nothing is ever answered without the person.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from email import message_from_bytes
from email.policy import default as email_policy
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    AttentionItem,
    DocumentFact,
    DocumentReference,
    DocumentReviewItem,
    DocumentSplitProposal,
    EmergencyContact,
    FileProcessingStep,
    FileRecord,
    InboundMail,
    LetterDraft,
    Matter,
    UserIntegration,
    UserProfile,
)
from app.utils.attention import CAUSE_GONE, CAUSE_OTHER, classify_delivery_failure, short_delivery_error
from app.utils.attention_items import (
    DROP,
    KIND_AGENT_QUESTION,
    KIND_ASSIGN,
    KIND_DELIVERY,
    KIND_DUPLICATE,
    KIND_EMERGENCY,
    KIND_FACT_DUE,
    KIND_LETTER,
    KIND_MAIL,
    KIND_MATTER,
    KIND_REVIEW,
    KIND_SPLIT,
    OPEN_WEB,
    context_of,
    document_name,
    failed_steps,
    is_sensitive,
    options_of,
)
from app.utils.date_candidates import date_suggestions
from app.utils.document_summary import destination_label
from app.utils.i18n import format_date, format_number, translate
from app.utils.letter_questions import likely_people
from app.utils.metadata_learning import normalise
from app.utils.metadata_prompt import contains_date
from app.utils.protection import clean_value, document_date, metadata_of
from app.utils.split_edit import load_data, ranges_of
from app.utils.trash import retention_days
from app.utils.tribe_inbox import members
from app.utils.tribe_people import Person, readable_name

REASON_UNREADABLE = "text_unreadable"
#: With less text than this, a detail that is not in it proves nothing.
_ENOUGH_TEXT = 200
#: How many letters of a stack a card shows; the page of the stack shows all.
MAX_PARTS = 12
#: Below this the AI was not sure that a letter starts and ends there.
_UNSURE_CUT = 0.6
CAUSE_UNCERTAIN = "uncertain"
"""The storage did not confirm the document, so it may be there already."""
CAUSE_MAIL_UNCERTAIN = "uncertain_mail"
"""The same for a mail server. DocuElevate never sends such a mail twice."""
#: Causes that sending the same document again does not change.
_LASTING_CAUSES = frozenset({"sign_in", "too_large", CAUSE_GONE, CAUSE_MAIL_UNCERTAIN})
#: How many files of a waiting mail a card names.
_MAX_ATTACHMENTS = 8
#: Shorter words of a sender, such as "AG" or "der", are found in almost every letter.
_SENDER_WORD = 4
#: English names the AI gives a type, and the text key ``document_type.<key>`` for it.
_TYPES = {
    **{
        key.replace("_", " "): key
        for key in (
            "invoice",
            "contract",
            "information",
            "letter",
            "receipt",
            "bank_statement",
            "certificate",
            "notice",
            "payment_reminder",
            "order_confirmation",
            "delivery_note",
            "insurance_policy",
            "report",
            "photo",
            "form",
            "application",
            "statement",
            "confirmation",
            "manual",
            "offer",
            "ticket",
            "payslip",
            "tax_assessment",
            "invitation",
            "newsletter",
            "advertisement",
            "cancellation",
            "credit_note",
            "medical_report",
            "power_of_attorney",
            "laboratory_report",
            "prescription",
            "referral",
            "credit_card_statement",
            "pension_statement",
            "rental_agreement",
            "employment_contract",
            "purchase_agreement",
            "tax_return",
            "tax_document",
            "tax_certificate",
            "utility_bill",
            "warranty",
            "itinerary",
            "boarding_pass",
            "presentation",
            "article",
            "brochure",
            "flyer",
            "minutes",
            "birth_certificate",
            "fine",
            "price_list",
            "questionnaire",
            "resume",
            "reference_letter",
            "voucher",
            "shipping_label",
            "envelope",
            "schedule",
            "list",
            "drawing",
            "screenshot",
            "order",
            "decision",
        )
    },
    "bill": "invoice",
    "agreement": "contract",
    "correspondence": "letter",
    "reminder": "payment_reminder",
    "account statement": "bank_statement",
    "booking confirmation": "confirmation",
    "quote": "offer",
    "quotation": "offer",
    "image": "photo",
    "photograph": "photo",
    "pay slip": "payslip",
    "user manual": "manual",
    "advertising": "advertisement",
    "lab report": "laboratory_report",
    "laboratory results": "laboratory_report",
    "lab results": "laboratory_report",
    "lease agreement": "rental_agreement",
    "lease": "rental_agreement",
    "sales contract": "purchase_agreement",
    "meeting minutes": "minutes",
    "cv": "resume",
    "curriculum vitae": "resume",
    "letter of reference": "reference_letter",
    "guarantee": "warranty",
    "official notice": "decision",
    "payment receipt": "receipt",
    "tax statement": "tax_certificate",
}
_NOTION_UNCERTAIN = ("Notion page creation outcome is", "Notion page was created, but")
_MAIL_UNCERTAIN = ("resend suppressed", "delivery outcome is uncertain")
_PAPERLESS = "Paperless processing failed"
#: Written by :func:`app.utils.pdf_delivery.size_message`.
_SIZES = re.compile(r"\((?P<size>\d+(?:\.\d+)?) MB, limit (?P<limit>\d+(?:\.\d+)?) MB\)")


@dataclass
class CardDetails:
    """The extra words of one card; everything is optional except ``consequences``."""

    #: What is known, on one line, e.g. sender and date.
    background: str = ""
    #: Answer key to one sentence about what the answer does.
    consequences: dict[str, str] = field(default_factory=dict)
    #: Key of the recommended answer, always with a ``reason``.
    recommended: str | None = None
    #: Why an answer is recommended, or what is wrong when none is.
    reason: str = ""
    #: The details a review asks about: ``key``, ``label``, ``value`` as stored and ``doubt``, empty for a good one.
    #: A doubtful date also has ``suggestions``, the days that stand in the document.
    fields: list[dict[str, Any]] = field(default_factory=list)
    #: What went wrong at each storage: ``place``, ``cause``, ``text`` and the storage's own ``message``.
    problems: list[dict[str, str]] = field(default_factory=list)
    #: More facts for the decision, one per line, e.g. the letters of a stack or the attachments of a mail.
    lines: list[str] = field(default_factory=list)
    #: The proposed letters of a stack: first and last page, ``text`` in words and whether the cut is ``unsure``.
    parts: list[dict[str, Any]] = field(default_factory=list)
    #: Answers that cannot help in this situation. They stay valid, but no channel offers them.
    futile: set[str] = field(default_factory=set)
    #: Answer key to a label that fits this situation better than the usual one.
    labels: dict[str, str] = field(default_factory=dict)


def _say(key: str, locale: str | None, **values: Any) -> str:
    return translate(f"decision_cards.{key}", locale, **values)


def _line(*parts: str | None) -> str:
    return " · ".join(part for part in parts if part)


def _letter_date(record: Any, locale: str | None) -> str | None:
    """Return the date of a document. It is stored in its suggested file name; only imports bring one of their own."""
    day = document_date(record)
    return format_date(day, locale or "en") if day else _date(metadata_of(record).get("date"), locale)


def _date(value: Any, locale: str | None) -> str | None:
    """Return a date from the document's details in the reader's way of writing, or as it stands."""
    text = clean_value(value)
    if text is None:
        return None
    try:
        return format_date(dt.date.fromisoformat(text[:10]), locale or "en")
    except ValueError:
        return text[:40]


def _amount(cents: Any, currency: Any, locale: str | None) -> str | None:
    if not isinstance(cents, int):
        return None
    return f"{format_number(cents / 100, locale or 'en')} {currency or 'EUR'}"


def sender_of(record: Any) -> str | None:
    """Return who sent the document, from its stored details."""
    details = metadata_of(record)
    return clean_value(details.get("absender")) or clean_value(details.get("sender"))


@dataclass
class _Pending:
    """Why a document waits for a check, and how sure the AI was about all of its details together.

    That number is never shown: it names no detail, and it is often 0 although every detail is right.
    """

    reasons: set[str] = field(default_factory=set)
    confidence: int | None = None


def _pending_reasons(db: Session, file_ids: list[int]) -> dict[int, _Pending]:
    """Return why each document waits for a check."""
    found: dict[int, _Pending] = {}
    for row in db.query(
        DocumentReviewItem.file_id, DocumentReviewItem.reason, DocumentReviewItem.confidence_score
    ).filter(DocumentReviewItem.file_id.in_(file_ids), DocumentReviewItem.status == "pending"):
        pending = found.setdefault(int(row.file_id), _Pending())
        pending.reasons.add(str(row.reason))
        if row.confidence_score is not None:
            pending.confidence = int(row.confidence_score)
    return found


def _sender_in_text(sender: str, text: str) -> bool:
    """Whether the name, or one longer word of it, stands in the letter. Logos are often read without the rest."""
    letters = normalise(text)
    words = [normalise(word) for word in sender.split()]
    return any(word in letters for word in [normalise(sender), *(w for w in words if len(w) >= _SENDER_WORD)] if word)


def _has_enough_text(record: FileRecord) -> bool:
    return len(str(record.ocr_text or "").strip()) >= _ENOUGH_TEXT


def type_in_words(record: Any, locale: str | None) -> str:
    """Return the type of a document in the reader's language. The AI often names it in English."""
    stored = clean_value(metadata_of(record).get("document_type")) or ""
    key = _TYPES.get(" ".join(stored.casefold().replace("_", " ").split()))
    return translate(f"document_type.{key}", locale) if key else stored


def nothing_doubtful(record: FileRecord) -> bool:
    """Whether sender and date stand in the text of the document and its type is known, so there is nothing to ask."""
    return _has_enough_text(record) and not any(one["doubt"] for one in review_fields(record, False, None))


def review_fields(record: FileRecord, unreadable: bool, locale: str | None) -> list[dict[str, Any]]:
    """Return sender, date and type of a document, each with what speaks against it."""
    day = document_date(record)
    stored = clean_value(metadata_of(record).get("date"))
    values = {
        "absender": sender_of(record) or "",
        "date": day.isoformat() if day else _iso(stored),
        "document_type": type_in_words(record, locale),
    }
    text = str(record.ocr_text or "")
    enough = _has_enough_text(record)
    in_text = {
        "absender": lambda value: _sender_in_text(value, text),
        "date": lambda value: contains_date(value, text),
    }

    def doubt(key: str, value: str) -> str:
        if not value:
            return "missing"
        if unreadable:
            return "unreadable"
        return "not_in_text" if enough and key in in_text and not in_text[key](value) else ""

    fields = []
    for key, value in values.items():
        why = doubt(key, value)
        fields.append(
            {
                "key": key,
                "label": _say(f"review.field_{key}", locale),
                "value": value,
                "doubt": _say(f"review.doubt_{why}", locale) if why else "",
            }
        )
    return fields


def _iso(value: str | None) -> str:
    """Return a stored date for a date field, or nothing when it is not a calendar date."""
    try:
        return dt.date.fromisoformat((value or "")[:10]).isoformat()
    except ValueError:
        return ""


def _review(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    pending = _pending_reasons(db, [int(record.id)]).get(int(record.id)) if record is not None else None
    return _checked(record, pending or _Pending(), locale)


def is_photo(record: Any) -> bool:
    """Whether this is a picture without a letter on it: described by the AI, without a sender and a date."""
    return bool(metadata_of(record).get("image_description")) and not sender_of(record) and not document_date(record)


def _checked(record: FileRecord | None, pending: _Pending, locale: str | None) -> CardDetails:
    """Return the card of a review with what speaks against each detail."""
    card = _review_card(record, pending, locale)
    if record is None:
        return card
    card.fields = review_fields(record, REASON_UNREADABLE in pending.reasons, locale)
    if is_photo(record):
        card.fields = [{**one, "doubt": ""} for one in card.fields]
        card.recommended, card.reason = "ok", _say("review.why_photo", locale)
        return card
    for one in card.fields:
        if one["key"] == "date" and one["doubt"] and (found := date_suggestions(record, locale)):
            one["suggestions"] = found
            if not one["value"]:
                one["doubt"] = _say("review.doubt_which_date", locale)
    if any(not one["value"] for one in card.fields):  # nobody can say that something missing is right
        card.labels["ok"] = _say("review.ok_missing_label", locale)
        card.consequences["ok"] = _say("review.ok_missing", locale)
    doubtful = [one["label"] for one in card.fields if one["doubt"]]
    if not card.reason and doubtful:
        card.recommended = OPEN_WEB
        card.reason = _say("review.why_not_in_text", locale, fields=", ".join(doubtful))
    elif not card.reason and _has_enough_text(record):
        card.reason = _say("review.why_all_found", locale)
        if pending.confidence is not None:  # nobody but the AI had a doubt, and it cannot say which
            card.recommended = "ok"
    elif not card.reason:
        card.reason = _say("review.why_little_text", locale)
    return card


def _known(record: Any, locale: str | None) -> str:
    """Return sender, date and type of a document on one line, as far as they are known."""
    sender, date = sender_of(record), _letter_date(record, locale)
    return _line(
        _say("sender", locale, value=sender[:80]) if sender else None,
        _say("date", locale, value=date) if date else None,
        type_in_words(record, locale)[:60],
    )


def _review_card(record: FileRecord | None, pending: _Pending, locale: str | None) -> CardDetails:
    card = CardDetails(consequences={key: _say(f"review.{key}", locale) for key in ("ok", OPEN_WEB)})
    if record is None:
        return card
    sender, date = sender_of(record), _letter_date(record, locale)
    card.background = _known(record, locale)
    missing = (
        "unreadable"
        if REASON_UNREADABLE in pending.reasons
        else "no_date"
        if not date
        else "no_sender"
        if not sender
        else None
    )
    if missing:
        card.recommended, card.reason = OPEN_WEB, _say(f"review.why_{missing}", locale)
    return card


def _split(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == item.file_id).first()
    data = load_data(row) if row is not None else {}
    correct = "correct" if len(ranges_of(data)) > 1 else "one_piece"
    card = CardDetails(consequences={"correct": _say(f"split.{correct}", locale), "wrong": _say("split.wrong", locale)})
    if row is not None and row.page_count and row.part_count:
        card.background = _line(
            _say("split.known", locale, pages=row.page_count, parts=row.part_count),
            _say("split.failed", locale) if data.get("apply_failed") else None,
        )
    if correct == "correct":
        card.parts = split_parts(data, locale)
        card.lines = [part["text"] for part in card.parts[:MAX_PARTS]]
        if len(card.parts) > MAX_PARTS:
            card.lines.append(_say("split.more", locale, count=len(card.parts) - MAX_PARTS))
    return card


def split_parts(data: dict[str, Any], locale: str | None) -> list[dict[str, Any]]:
    """Return the letters of a proposal with what the AI took them for."""
    parts = []
    known = [part for part in data.get("parts") or [] if isinstance(part, dict)]
    for number, (first, last) in enumerate(ranges_of(data), start=1):
        part = known[number - 1] if number <= len(known) else {}
        sure = part.get("confidence")
        unsure = isinstance(sure, (int, float)) and sure < _UNSURE_CUT
        name = " ".join(str(part.get("kind") or "").split())[:80] or _say("split.part", locale, number=number)
        pages = (
            _say("split.page", locale, page=first + 1)
            if first == last
            else _say("split.pages", locale, first=first + 1, last=last + 1)
        )
        text = _line(name, pages, _say("split.unsure", locale) if unsure else None)
        parts.append({"start": first + 1, "end": last + 1, "text": text, "unsure": unsure})
    return parts


def _assign(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    candidates = [str(person) for person in context_of(item).get("candidates") or []]
    card = CardDetails(consequences={OPEN_WEB: _say(f"assign_person.{OPEN_WEB}", locale)})
    for option in options_of(item):
        if option["key"] != OPEN_WEB:
            card.consequences[option["key"]] = _say("assign_person.person", locale, name=option.get("label", ""))
    if record is None or not record.tribe_id:
        return card
    if not is_sensitive(record):
        card.background = _known(record, locale)
    everyone = members(db, str(record.tribe_id))
    names = {
        str(row.user_id): row.display_name
        for row in db.query(UserProfile.user_id, UserProfile.display_name).filter(UserProfile.user_id.in_(everyone))
    }
    likely = likely_people(db, record, [Person(one, readable_name(names.get(one), one)) for one in everyone])
    # Two likely people are no recommendation, and neither is one without anything on the letter to show for it.
    if len(likely.people) == 1 and likely.reasons and str(likely.people[0].user_id) in candidates:
        why = likely.reasons[0]
        card.recommended = f"person_{candidates.index(str(likely.people[0].user_id)) + 1}"
        card.reason = translate(f"next.ask.why_{why['signal']}", locale, value=why["value"], name=why["name"])
    elif len(likely.people) > 1:
        card.reason = _say(
            "assign_person.why_several", locale, names=", ".join(str(one.name) for one in likely.people[:3])
        )
    elif not likely.people:
        card.reason = _say("assign_person.why_nobody", locale)
    return card


def _delivery(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    card = CardDetails(consequences={key: _say(f"delivery.{key}", locale) for key in ("retry", OPEN_WEB)})
    # What got there in the meantime is no part of the question any more.
    steps = failed_steps(db, item) or [str(step) for step in context_of(item).get("steps") or []]
    own = {
        int(row.id): row
        for row in db.query(UserIntegration.id, UserIntegration.name, UserIntegration.paused_at).filter(
            UserIntegration.owner_id == item.owner_id
        )
    }
    names = {key: str(row.name) for key, row in own.items()}
    labels = [destination_label(step.removeprefix("upload_to_"), names) for step in steps]
    if any(labels):
        card.background = _say("delivery.known", locale, places=", ".join(dict.fromkeys(filter(None, labels))))
    known = dict(zip(steps, labels, strict=True))
    failed = (
        db.query(FileProcessingStep.step_name, FileProcessingStep.error_message)
        .filter(
            FileProcessingStep.file_id == item.file_id,
            FileProcessingStep.step_name.in_(steps),
            FileProcessingStep.status == "failure",
        )
        .order_by(FileProcessingStep.step_name)
        .all()
    )
    paused = {f"upload_to_user_integration_{key}" for key, row in own.items() if row.paused_at}
    for row in failed:
        step = str(row.step_name)
        card.problems.append(delivery_problem(str(row.error_message or ""), known[step] or "", step in paused, locale))
    causes = {problem["cause"] for problem in card.problems}
    # Sending again changes nothing while the storage refuses the sign-in or the size.
    if causes & {"sign_in", "too_large"}:
        card.recommended = OPEN_WEB
    elif causes == {"unreachable"}:
        card.recommended = "retry"
    card.reason = " ".join(dict.fromkeys(problem["text"] for problem in card.problems))
    if not failed:
        card.reason = _say("delivery.running", locale)
    if causes and causes <= _LASTING_CAUSES:
        card.futile.add("retry")
    return card


def delivery_problem(error: str, place: str, paused: bool, locale: str | None) -> dict[str, str]:
    """Return what kept a document from reaching *place*: ``cause``, ``text`` in plain words and the ``message``."""
    if not place:
        # A step of a destination that is not the owner's any more may name one of another account.
        return {"place": "", "cause": CAUSE_GONE, "text": _say("delivery.why_gone", locale), "message": ""}
    message = short_delivery_error(error)
    cause = "sign_in" if paused else classify_delivery_failure(error)
    values: dict[str, str] = {}
    if any(words in error for words in _NOTION_UNCERTAIN):
        cause, key = CAUSE_UNCERTAIN, "uncertain"
    elif any(words in error for words in _MAIL_UNCERTAIN):
        cause, key = CAUSE_MAIL_UNCERTAIN, "uncertain_mail"
    elif cause == "too_large" and (sizes := _SIZES.search(error)):
        key = "too_large_sizes"
        values = {name: format_number(float(sizes[name]), locale or "en")[:-1] for name in ("size", "limit")}
    elif cause != CAUSE_OTHER:
        key = cause
    elif message.startswith(_PAPERLESS):
        # Until December 2026 the reason of Paperless was not kept.
        key = "paperless" if message != _PAPERLESS else "paperless_silent"
    else:
        key = "other" if message else "unknown"
    return {
        "place": place,
        "cause": cause,
        "text": _say(f"delivery.why_{key}", locale, place=place, message=message, **values),
        "message": message,
    }


def _fact_due(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    from app.utils.fact_reminders import MIN_CONFIDENCE_FOR_LEAD

    card = CardDetails(consequences={key: _say(f"fact_due.{key}", locale) for key in ("done", DROP)})
    fact = db.get(DocumentFact, context_of(item).get("fact_id") or 0)
    if fact is not None:
        card.background = _line(
            _amount(fact.amount_cents, fact.currency, locale),
            _say("fact_due.payee", locale, name=str(fact.payee)[:80]) if fact.payee else None,
            _say("fact_due.reference", locale, value=str(fact.payment_reference)[:80])
            if fact.payment_reference
            else None,
            _reminder(db, fact, locale),
        )
        if fact.source == "ai" and fact.evidence:
            card.lines.append(_say("fact_due.evidence", locale, text=" ".join(str(fact.evidence).split())[:200]))
        if fact.confidence is not None and fact.confidence < MIN_CONFIDENCE_FOR_LEAD:
            card.lines.append(_say("fact_due.unsure", locale))
    return card


def _reminder(db: Session, fact: DocumentFact, locale: str | None) -> str | None:
    """Say of a payment reminder whether its one invoice was paid, and what was added (#1940)."""
    from app.services.matters import linked_matter
    from app.services.payment_reminders import claims_of, describe, describe_extra

    matter = linked_matter(db, int(fact.file_id)) if fact.kind == "payment_due" else None
    if matter is None or matter.owner_id != fact.owner_id:
        return None
    owner = str(matter.owner_id) if matter.owner_id else None
    claim = next((one for one in claims_of(db, int(matter.id), owner) if one.letter.id == fact.file_id), None)
    if claim is None or len(claim.invoices) != 1:
        return None
    return _line(describe(claim.invoices[0], claim.statement_day, locale), describe_extra(claim, locale))


def _attachments(mail: InboundMail) -> list[str] | None:
    """Return the names of the files in a waiting mail, or ``None`` when its original cannot be read."""
    from app.services.inbound_mail import raw_file

    path = raw_file(mail)
    if path is None:
        return None
    try:
        message = message_from_bytes(path.read_bytes(), policy=email_policy)
        found = [part.get_filename() for part in message.walk() if part.get_content_maintype() != "multipart"]
    except Exception:  # noqa: BLE001 - a broken mail must not take the page down
        return None
    return [" ".join(str(name).split())[:80] for name in found if name]


def _mail(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    card = CardDetails(consequences={key: _say(f"mail.{key}", locale) for key in ("allow", "once", "reject")})
    mail = db.get(InboundMail, context_of(item).get("mail_id") or 0)
    if mail is None:
        return card
    if mail.received_at:
        card.background = _say("mail.received", locale, date=format_date(mail.received_at.date(), locale or "en"))
    names = _attachments(mail)
    if names:
        card.lines = [_say("mail.attachment", locale, name=name) for name in names[:_MAX_ATTACHMENTS]]
        if len(names) > _MAX_ATTACHMENTS:
            card.lines.append(_say("mail.more", locale, count=len(names) - _MAX_ATTACHMENTS))
    elif names is not None:
        card.lines = [_say("mail.no_attachment", locale)]
        card.recommended, card.reason = "reject", _say("mail.why_empty", locale)
    if mail.hold_reason == "suspicious":
        card.recommended, card.reason = "reject", _say("mail.why_suspicious", locale)
    return card


def _emergency(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    """A trusted person's request (#1543). No recommendation: only the owner knows whether it is an emergency."""
    from app.services.emergency_folder import when

    card = CardDetails(consequences={key: _say(f"emergency.{key}", locale) for key in ("emergency_refuse", OPEN_WEB)})
    contact = db.get(EmergencyContact, context_of(item).get("contact_id") or 0)
    if contact is not None and contact.attention_item_id == item.id and contact.opens_at:
        card.background = _say("emergency.known", locale, date=when(contact.opens_at, locale or "en"))
    return card


def _letter(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    """A letter of an assistant that should go out by post. No recommendation: that is the person's own business."""
    from app.services.letter_pdf import Address
    from app.services.reply_drafts import content_of

    card = CardDetails(consequences={key: _say(f"letter.{key}", locale) for key in (OPEN_WEB, "letter_refuse")})
    draft = db.get(LetterDraft, context_of(item).get("draft_id") or 0)
    wish = content_of(draft).get("request") if draft is not None else None
    if draft is None or not wish:
        return card
    content = content_of(draft)
    way = (
        translate(f"letters.kind_{wish['registered']}", locale) if wish["registered"] else _say("letter.plain", locale)
    )
    card.background = _line(way, _amount(wish["price_cents"], "EUR", locale))
    card.lines = [
        _say("letter.by", locale, name=content.get("assistant", "")),
        _say("letter.subject", locale, subject=content["subject"]),
        _say("letter.to", locale, address=", ".join(Address(**content["recipient"]).lines())),
    ]
    if enclosed := content.get("enclosures"):
        card.lines.append(_say("letter.enclosures", locale, names=", ".join(one["title"] for one in enclosed)))
    return card


def _matter(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    """A letter that may belong to an earlier one (#1936). The rules were not certain; the AI may have an opinion."""
    card = CardDetails(consequences={key: _say(f"matter.{key}", locale) for key in ("matter_yes", "matter_no")})
    context = context_of(item)
    for number, matter_id in enumerate(context.get("matters") or [], start=1):
        matter = db.get(Matter, matter_id)
        if matter is not None:
            card.consequences[f"matter_{number}"] = _say("matter.join", locale, title=str(matter.title)[:120])
    other = db.get(FileRecord, context.get("other") or 0)
    if other is not None:
        date = _letter_date(other, locale)
        numbers = db.query(DocumentReference.value).filter(
            DocumentReference.file_id == item.file_id, DocumentReference.value_key.in_(context.get("keys") or [])
        )
        card.background = _line(
            _say("matter.earlier", locale, title=document_name(other)),
            sender_of(other),
            _say("date", locale, value=date) if date else None,
            _say("matter.number", locale, value=", ".join(str(value) for (value,) in numbers))
            if numbers.count()
            else None,
        )
        opinion = (context.get("ai") or {}) if other.owner_id == item.owner_id else {}
        if (answer := opinion.get("answer")) in ("yes", "no", "unsure"):
            sides = opinion.get("sides")
            card.reason = (
                _say("matter.ai_split", locale, yes=sides["yes"], no=sides["no"])
                if sides
                else _say(f"matter.ai_{answer}", locale, reason=opinion["reason"])
            )
            card.recommended = f"matter_{answer}" if answer != "unsure" else None
    return card


def _duplicate(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    """A new document that is in the archive already. What is recommended follows from fixed rules, not from an AI."""
    from app.services.duplicate_check import DROP_NEW, KEEP_BOTH, REPLACE_OLD, check_of, details_of, recommendation
    from app.utils.duplicate_card import fact_lines, reason

    days = retention_days()
    card = CardDetails(
        consequences={key: _say(f"duplicate.{key}", locale, days=days) for key in (DROP_NEW, REPLACE_OLD, KEEP_BOTH)}
    )
    check = check_of(db, item.file_id)
    other = db.get(FileRecord, check.other_id or 0) if check is not None else None
    if check is None or other is None or other.owner_id != item.owner_id:
        return card
    details = details_of(check)
    card.background = _say("duplicate.there", locale, title=document_name(other))
    card.lines = fact_lines(details, locale)
    card.reason = reason(details, locale)
    best = recommendation(check)
    card.recommended = best if best in {option["key"] for option in options_of(item)} else None
    return card


def tax_consequence(decision: dict[str, Any], locale: str | None) -> str:
    """Say what an answer of an assistant's question does to the tax entry it is about."""
    if not decision.get("counts"):
        return translate("agent_questions.tax_not_relevant", locale)
    parts = [translate("agent_questions.tax_confirms", locale)]
    if purpose := decision.get("purpose"):
        parts.append(f"{translate('tax.field_purpose', locale)}: {translate(f'tax.purpose.{purpose}', locale)}.")
    if (share := decision.get("share_percent")) is not None:
        parts.append(f"{translate('tax.field_share', locale)}: {share}.")
    return " ".join(parts)


def _agent_question(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    context = context_of(item)
    card = CardDetails(
        background=_line(
            _amount(context.get("amount_cents"), context.get("currency"), locale),
            _date(context.get("date"), locale),
            context.get("person"),
        ),
        consequences={str(key): str(text) for key, text in (context.get("consequences") or {}).items()},
        recommended=context.get("recommended"),
        reason=str(context.get("reason") or ""),
    )
    # What an answer does to a tax entry is said by DocuElevate, never in the words of the assistant.
    if context.get("tax_item_id"):
        nothing = _say("agent_question.tax_untouched", locale)
        decisions = context.get("tax") or {}
        card.consequences = {
            option["key"]: tax_consequence(decisions[option["key"]], locale) if option["key"] in decisions else nothing
            for option in options_of(item)
        }
    return card


_BUILDERS = {
    KIND_REVIEW: _review,
    KIND_SPLIT: _split,
    KIND_ASSIGN: _assign,
    KIND_DELIVERY: _delivery,
    KIND_FACT_DUE: _fact_due,
    KIND_AGENT_QUESTION: _agent_question,
    KIND_MAIL: _mail,
    KIND_EMERGENCY: _emergency,
    KIND_MATTER: _matter,
    KIND_LETTER: _letter,
    KIND_DUPLICATE: _duplicate,
}


def card_details(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    """Return the extra words of the card for *item*. The reader must be somebody who may answer it."""
    return _BUILDERS[str(item.kind)](db, item, record, locale)

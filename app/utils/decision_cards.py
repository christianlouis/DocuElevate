"""What turns an open question into a decision card: what each answer does, what is known, and what helps to decide.

The questions, their answers and the permission check stay in :mod:`app.utils.attention_items`; this only adds words for
a signed-in person. A recommendation always comes with its reason and is only made where something on record supports
it: a missing detail, a name on the letter, why a storage refused it, a suspicious sender or the word of the assistant
that asked. For two letters that may belong together it can be the opinion of the AI, which is named as such (see
:mod:`app.utils.matter_ai`). Nothing here calls the AI, and nothing is ever answered without the person.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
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
    Matter,
    UserIntegration,
    UserProfile,
)
from app.utils.attention import CAUSE_OTHER, classify_delivery_failure
from app.utils.attention_items import (
    KIND_AGENT_QUESTION,
    KIND_ASSIGN,
    KIND_DELIVERY,
    KIND_EMERGENCY,
    KIND_FACT_DUE,
    KIND_MAIL,
    KIND_MATTER,
    KIND_REVIEW,
    KIND_SPLIT,
    OPEN_WEB,
    context_of,
    document_name,
    options_of,
)
from app.utils.default_tree import REVIEW_REASON as REASON_NO_DATE
from app.utils.document_summary import destination_label
from app.utils.i18n import format_date, format_number, translate
from app.utils.letter_questions import likely_people
from app.utils.protection import clean_value, document_date, metadata_of
from app.utils.split_edit import load_data, ranges_of
from app.utils.tribe_inbox import members
from app.utils.tribe_people import Person, readable_name

REASON_UNREADABLE = "text_unreadable"


@dataclass
class CardDetails:
    """The extra words of one card; everything is optional except ``consequences``."""

    #: What is known, on one line, e.g. sender and date.
    background: str = ""
    #: Answer key to one sentence about what the answer does.
    consequences: dict[str, str] = field(default_factory=dict)
    #: Key of the recommended answer, always with a ``reason``.
    recommended: str | None = None
    reason: str = ""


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


def _pending_reasons(db: Session, file_ids: list[int]) -> dict[int, set[str]]:
    """Return why each document waits for a check."""
    reasons: dict[int, set[str]] = {}
    for row in db.query(DocumentReviewItem.file_id, DocumentReviewItem.reason).filter(
        DocumentReviewItem.file_id.in_(file_ids), DocumentReviewItem.status == "pending"
    ):
        reasons.setdefault(int(row.file_id), set()).add(str(row.reason))
    return reasons


def _review(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    reasons = _pending_reasons(db, [int(record.id)]).get(int(record.id), set()) if record is not None else set()
    return _review_card(record, reasons, locale)


def _review_card(record: FileRecord | None, reasons: set[str], locale: str | None) -> CardDetails:
    card = CardDetails(consequences={key: _say(f"review.{key}", locale) for key in ("ok", OPEN_WEB)})
    if record is None:
        return card
    details = metadata_of(record)
    sender = sender_of(record)
    date = _letter_date(record, locale)
    card.background = _line(
        _say("sender", locale, value=sender[:80]) if sender else None,
        _say("date", locale, value=date) if date else None,
        (clean_value(details.get("document_type")) or "")[:60],
    )
    missing = (
        "unreadable"
        if REASON_UNREADABLE in reasons
        else "no_date"
        if REASON_NO_DATE in reasons or not date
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
    return card


def _assign(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    candidates = [str(person) for person in context_of(item).get("candidates") or []]
    card = CardDetails(consequences={OPEN_WEB: _say(f"assign_person.{OPEN_WEB}", locale)})
    for option in options_of(item):
        if option["key"] != OPEN_WEB:
            card.consequences[option["key"]] = _say("assign_person.person", locale, name=option.get("label", ""))
    if record is None or not record.tribe_id:
        return card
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
    return card


def _delivery(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    card = CardDetails(consequences={key: _say(f"delivery.{key}", locale) for key in ("retry", OPEN_WEB)})
    steps = [str(step) for step in context_of(item).get("steps") or []]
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
    failed = (
        db.query(FileProcessingStep.error_message)
        .filter(
            FileProcessingStep.file_id == item.file_id,
            FileProcessingStep.step_name.in_(steps),
            FileProcessingStep.status == "failure",
        )
        .all()
    )
    causes = {classify_delivery_failure(row.error_message) for row in failed}
    paused = {f"upload_to_user_integration_{key}" for key, row in own.items() if row.paused_at}
    if paused & set(steps):
        causes.add("sign_in")
    # Sending again changes nothing while the storage refuses the sign-in or the size.
    cause = next((one for one in ("sign_in", "too_large", CAUSE_OTHER, "unreachable") if one in causes), CAUSE_OTHER)
    if cause != CAUSE_OTHER:
        card.recommended = "retry" if cause == "unreachable" else OPEN_WEB
        card.reason = _say(f"delivery.why_{cause}", locale)
    return card


def _fact_due(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    card = CardDetails(consequences={"done": _say("fact_due.done", locale)})
    fact = db.get(DocumentFact, context_of(item).get("fact_id") or 0)
    if fact is not None:
        due = format_date(fact.due_date, locale or "en") if fact.due_date else None
        card.background = _line(
            _say("fact_due.known", locale, date=due) if due else None,
            _amount(fact.amount_cents, fact.currency, locale),
            str(fact.payee or "")[:80],
            _reminder(db, fact, locale),
        )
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


def _mail(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    card = CardDetails(consequences={key: _say(f"mail.{key}", locale) for key in ("allow", "once", "reject")})
    mail = db.get(InboundMail, context_of(item).get("mail_id") or 0)
    if mail is not None and mail.hold_reason == "suspicious":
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
}


def card_details(db: Session, item: AttentionItem, record: FileRecord | None, locale: str | None) -> CardDetails:
    """Return the extra words of the card for *item*. The reader must be somebody who may answer it."""
    return _BUILDERS[str(item.kind)](db, item, record, locale)


def group_card_details(
    db: Session, items: list[AttentionItem], records: dict[int, FileRecord], locale: str | None
) -> list[CardDetails]:
    """Return the extra words of each of *items*, which are all of one kind, with few queries for many reviews."""
    if items[0].kind != KIND_REVIEW:
        return [card_details(db, item, records.get(int(item.file_id or 0)), locale) for item in items]
    reasons = _pending_reasons(db, list(records))
    return [
        _review_card(records.get(file_id), reasons.get(file_id, set()), locale)
        for file_id in (int(item.file_id or 0) for item in items)
    ]

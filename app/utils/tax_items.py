"""Tax relevance of documents (#1529): validate the model's suggestion and keep one item per person.

The model proposes ``tax`` inside the metadata JSON.  Everything it writes is checked here.  A suggestion is only
``suggested``; nothing is ``confirmed`` without the user, except documents whose type names the category
unmistakably (wage statement, bank tax certificate, donation receipt) when the document states the year.
A tax item never changes who can see the document.  No amounts or notes are written to a log line.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.models import DocumentRecipient, FileRecord, TaxItem
from app.utils.own_invoices import INCOME, MISTAKEN, is_bill_of_others, names_of, wrote_invoice
from app.utils.tax_categories import MAX_YEAR, MIN_YEAR, certain_category, default_purpose, normalize_category
from app.utils.tax_learning import advise_new
from app.utils.tax_places import place_new

logger = logging.getLogger(__name__)

STATUSES = ("suggested", "confirmed", "rejected")
MAX_AMOUNT_CENTS = 10**10
NO_TAX_COMMUNICATION = {"werbung", "newsletter"}
STATEMENT = "kontoauszug"
#: What the model may say about the purpose; a rented property is named by the person.
MODEL_PURPOSES = ("private", "business")


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_tax(raw: Any, metadata: dict[str, Any] | None = None, today: dt.date | None = None) -> dict[str, Any] | None:
    """Return the validated suggestion of a model answer, or ``None`` when the document is not tax relevant.

    The year must be plausible and not in the future, and the category must be a known key.  Advertising and
    newsletters are never tax relevant, and a bank statement is no expense of its own: its payments have receipts.
    """
    metadata = metadata or {}
    kind = str(metadata.get("kommunikationsart") or "").strip().lower()
    if kind in NO_TAX_COMMUNICATION:
        return None
    if not isinstance(raw, dict) or raw.get("relevant") is not True:
        return None
    today = today or dt.date.today()
    year = _int(raw.get("year"))
    if year is None or not (MIN_YEAR <= year <= min(MAX_YEAR, today.year)):
        return None
    category = normalize_category(raw.get("category"))
    if category is None or (
        kind == STATEMENT and category in ("business_expense", "business_income", "travel", "other")
    ):
        return None
    purpose = raw.get("purpose")
    cents = _int(raw.get("amount_cents"))
    if cents is not None and not (0 <= cents <= MAX_AMOUNT_CENTS):
        cents = None
    confidence = _int(raw.get("confidence"))
    note = raw.get("note")
    return {
        "tax_year": year,
        "category": category,
        "purpose": purpose if purpose in MODEL_PURPOSES else None,
        "amount_cents": cents,
        "confidence": min(max(confidence, 0), 100) if confidence is not None else None,
        "note": " ".join(note.split())[:300] if isinstance(note, str) and note.strip() else None,
    }


def persons_for(db: Session, record: FileRecord) -> list[str | None]:
    """Whose return the document belongs to: its recipients when recorded (Trennung), else the owner."""
    recipients = [
        row.user_id
        for row in db.query(DocumentRecipient)
        .filter(DocumentRecipient.file_id == record.id)
        .order_by(DocumentRecipient.id)
        .all()
    ]
    owner: str | None = str(record.owner_id) if record.owner_id else None
    return list(dict.fromkeys(recipients)) or [owner]


def replace_ai_items(
    db: Session,
    record: FileRecord,
    suggestion: dict[str, Any] | None,
    metadata: dict[str, Any] | None = None,
    text: str | None = None,
) -> int:
    """Store the suggestion of a fresh extraction and return how many items were added.

    *text* is the text of the letter when it is not stored on the record yet.

    Open ``ai`` suggestions are replaced.  Items a person created, confirmed or rejected stay as they are, and the
    model's version of them is not added again.
    """
    metadata = metadata or {}
    db.query(TaxItem).filter(
        TaxItem.file_id == record.id, TaxItem.source == "ai", TaxItem.status == "suggested"
    ).delete(synchronize_session=False)
    if suggestion is None:
        db.commit()
        return 0
    certain = certain_category(metadata.get("document_type"), metadata.get("title"))
    status = "confirmed" if certain else "suggested"
    known: set[tuple[Any, ...]] = {
        (i.tax_year, category_said, i.person_owner_id)
        for i in db.query(TaxItem).filter_by(file_id=record.id)
        for category_said in (i.category, i.first_category)  # an answer to the model's first group stands as well
    }
    added: list[TaxItem] = []
    said: dict[int, str] = {}  # the group before our own rules, by id() of the entry
    for person in persons_for(db, record):
        category = certain or suggestion["category"]
        purpose = suggestion.get("purpose")
        names = names_of(db, person)
        if is_bill_of_others(metadata, names, category):  # only the person who gets the bill can deduct it
            continue
        # An invoice the person wrote is money they get, whatever the model says.
        if category in MISTAKEN and wrote_invoice(metadata, names):
            category, purpose = INCOME, None
        if (suggestion["tax_year"], category, person) in known:
            continue
        item = TaxItem(
            file_id=record.id,
            owner_id=record.owner_id,
            person_owner_id=person,
            tax_year=suggestion["tax_year"],
            category=category,
            # The category usually says what it is for. It stays a suggestion until the person confirms it.
            purpose=purpose or default_purpose(category),
            amount_cents=suggestion["amount_cents"],
            note=suggestion["note"],
            confidence=suggestion["confidence"],
            source="ai",
            status=status,
        )
        said[id(item)] = certain or suggestion["category"]
        added.append(item)
    place_new(db, record, added, metadata, text)  # whose return, and which property
    # Only the person who gets a utility bill can deduct it.
    added = [i for i in added if not is_bill_of_others(metadata, names_of(db, i.person_owner_id), said[id(i)])]
    advise_new(db, added, metadata)  # what the person said about earlier letters of this kind
    added = [i for i in added if (i.tax_year, i.category, i.person_owner_id) not in known]
    db.add_all(added)
    db.commit()
    return len(added)


def item_to_dict(item: TaxItem) -> dict[str, Any]:
    """Return the JSON shape the API uses."""
    return {
        "id": item.id,
        "file_id": item.file_id,
        "tax_year": item.tax_year,
        "person_owner_id": item.person_owner_id,
        "category": item.category,
        "amount_cents": item.amount_cents,
        "note": item.note,
        "confidence": item.confidence,
        "source": item.source,
        "status": item.status,
        "purpose": item.purpose,
        "project_label": item.project_label,
        "share_percent": 100 if item.share_percent is None else item.share_percent,
        "reason": item.reason,
        "travel_kind": item.travel_kind,
        "advice": item.advice,
        "advice_out": bool(item.advice_out),
        "advice_reason": item.advice_reason,
    }

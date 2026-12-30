"""Invoices a person wrote themselves: money they get, not a cost.

The model reads "invoice" and "business" and tends to answer ``business_expense``, although the sender is the person
the document belongs to.  Whether somebody wrote an invoice can be told without AI: the sender carries their name and
the recipient does not.  Such a document counts as ``business_income`` and asks nobody to pay anything.

Names come from the person's profile and from the names their Tribe keeps for sorting post.  A double name also
matches with one of its parts ("Christian Muster-Beispiel" also signs as "Christian Beispiel").  No names are logged.

A utility bill (Nebenkostenabrechnung) follows its own rule: it lowers the tax of the person it is addressed to, and
nobody else's.  The one a landlord writes to their tenants is neither a cost nor business income.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from sqlalchemy.orm import Session

from app.models import DocumentFact, FileRecord, RecipientProfile, TaxItem, TaxPerson, UserProfile
from app.utils.tax_categories import default_purpose

INCOME = "business_income"
#: What the model may have said about an own invoice by mistake.  Rent, donations and the like stay as they are.
MISTAKEN = ("business_expense", "travel", "work_expenses", "other")
#: What the model says about a utility bill when it takes it for a cost of the reader.
_BILL_CATEGORIES = (*MISTAKEN, "household_services")
_UTILITY_BILL = re.compile(r"(?:neben|betriebs|heiz)kosten.*abrechnung|abrechnung.*(?:neben|betriebs|heiz)kosten", re.S)
_NOT_A_NAME = {"familie", "fam", "eheleute", "ehepaar", "und", "u", "an", "unknown", "unbekannt"}
_TITLES = {"dr", "prof", "med", "jur", "dipl", "ing", "herr", "herrn", "frau", "mr", "mrs", "ms"}


def _words(text: object) -> list[str]:
    folded = unicodedata.normalize("NFKC", str(text or "")).casefold()
    for src, dst in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        folded = folded.replace(src, dst)
    return re.findall(r"\w+", folded)


def _name_parts(name: str) -> tuple[str, frozenset[str]] | None:
    """First name and the parts of the last name, or ``None`` when *name* is no full name."""
    if "@" in name:
        return None
    if name.count(",") == 1:  # "Muster, Tine"
        last, first = name.split(",")
        name = f"{first} {last}"
    chunks = [words for chunk in name.split() if (words := [w for w in _words(chunk) if w not in _TITLES])]
    return (chunks[0][0], frozenset(chunks[-1])) if len(chunks) >= 2 else None


def is_person(text: object, names: Iterable[str]) -> bool:
    """Does *text* (a sender or recipient) carry the first name and a last name of one of *names*?"""
    found = set(_words(text))
    parts = [part for name in names if (part := _name_parts(name))]
    return any(first in found and last & found for first, last in parts)


def _texts(raw: Any) -> list[str]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [str(value) for value in values] if isinstance(values, list) else []


def names_of(db: Session, user_id: str | None) -> list[str]:
    """Every name we know for a person: the profile's and the ones of their recipient profiles."""
    if not user_id:
        return []
    if user_id.startswith("taxperson:"):  # somebody without an account, see app.utils.tax_places
        person = db.get(TaxPerson, int(user_id.removeprefix("taxperson:") or 0))
        return [str(person.name), *_texts(person.names)] if person else []
    names = [str(row[0] or "") for row in db.query(UserProfile.display_name).filter(UserProfile.user_id == user_id)]
    profiles = db.query(RecipientProfile.names, RecipientProfile.aliases).filter(
        RecipientProfile.user_id == user_id, RecipientProfile.kind == "person"
    )
    for row in profiles:
        for raw in row:
            names += _texts(raw)
    return [name for name in dict.fromkeys(names) if name.strip()]


def wrote_invoice(metadata: dict[str, Any], names: list[str]) -> bool:
    """Is this an invoice that the person with *names* wrote to somebody else?"""
    kind = str(metadata.get("kommunikationsart") or "").strip().lower()
    document_type = str(metadata.get("document_type") or "").lower()
    if kind != "rechnung" and "rechnung" not in document_type and "invoice" not in document_type:
        return False
    sent = any(is_person(metadata.get(field), names) for field in ("absender", "correspondent"))
    return sent and not is_person(metadata.get("empfaenger"), names)


def _names_somebody_else(text: object, names: list[str]) -> bool:
    """Does *text* name a recipient outside the person's family?

    Somebody with the same last name may be a relative whose tax return the person does, so that is not certain.
    """
    lasts = {word for name in names if (part := _name_parts(name)) for word in part[1]}
    words = set(_words(text))
    if not lasts or lasts & words or is_person(text, names):
        return False
    return bool(words - _TITLES - _NOT_A_NAME)


def is_bill_of_others(metadata: dict[str, Any], names: list[str], category: str) -> bool:
    """Is this a utility bill addressed to somebody else, which the person with *names* cannot deduct?"""
    if category not in _BILL_CATEGORIES:
        return False
    if not any(_UTILITY_BILL.search(str(metadata.get(key) or "").lower()) for key in ("document_type", "title")):
        return False
    return _names_somebody_else(metadata.get("empfaenger"), names)


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        data = json.loads(str(record.ai_metadata or "{}"))
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def correct_suggestions(db: Session, rows: list[tuple[TaxItem, FileRecord]], apply: bool) -> list[int]:
    """Turn open AI suggestions on own invoices into income; returns the ids of the documents concerned.

    Suggestions on utility bills addressed to somebody else are rejected, so they can still be taken back.

    Entries a person or an assistant wrote, confirmed or rejected stay as they are.  Open payments that the AI read
    from such an invoice are dismissed: nobody pays their own invoice.  Without *apply* nothing changes.
    """
    from app.utils.upcoming import invalidate_upcoming_counts

    names: dict[str | None, list[str]] = {}
    found: dict[int, FileRecord] = {}
    written: set[int] = set()
    for item, record in rows:
        if item.source != "ai" or item.status != "suggested" or item.category not in _BILL_CATEGORIES:
            continue
        person = str(item.person_owner_id) if item.person_owner_id else None
        if person not in names:
            names[person] = names_of(db, person)
        metadata = _metadata(record)
        own = wrote_invoice(metadata, names[person])
        if is_bill_of_others(metadata, names[person], str(item.category)):
            found[int(record.id)] = record
            if own:
                written.add(int(record.id))
            if apply:
                item.status = "rejected"
            continue
        if not own or item.category not in MISTAKEN:
            continue
        found[int(record.id)] = record
        written.add(int(record.id))
        if apply:
            item.category, item.purpose, item.travel_kind = INCOME, default_purpose(INCOME), None
            # What was learned about the wrong group no longer counts.
            item.first_category = item.advice = item.advice_reason = None
            item.advice_out = False
    if apply and found:
        ids = list(written)
        now = dt.datetime.now(dt.timezone.utc)
        for start in range(0, len(ids), 500):
            db.query(DocumentFact).filter(
                DocumentFact.file_id.in_(ids[start : start + 500]),
                DocumentFact.kind == "payment_due",
                DocumentFact.source == "ai",
                DocumentFact.status == "open",
            ).update({DocumentFact.status: "dismissed", DocumentFact.resolved_at: now}, synchronize_session=False)
        db.commit()
        for owner in {str(record.owner_id) if record.owner_id else None for record in found.values()}:
            invalidate_upcoming_counts(owner)
    return sorted(found)

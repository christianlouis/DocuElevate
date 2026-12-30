"""Learn from what a person answered about tax entries, without AI.

Whoever says twice in a row that letters of one kind from one sender belong to a group (or not in the tax return) gets
the same suggestion for the next ones.  After every answer the open suggestions are looked at again; a new letter gets
it when it is read.  Only suggestions change: the person still confirms each letter, alone or several together.

Answers never leave the person they are about: the owner of the documents and the person of the tax return both match.
No sender, title or amount is written to a log line.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, TaxItem
from app.utils.contracts import provider_key
from app.utils.own_invoices import INCOME
from app.utils.tax_categories import default_purpose

#: So many equal answers in a row make a rule; so many of the last ones are looked at and must agree.
MIN_ANSWERS = 2
LAST_ANSWERS = 5
#: ``TaxItem.advice``: who changed the first suggestion.
BY_ANSWERS = "answers"
BY_AI = "ai"


@dataclass
class _Answers:
    """The latest answers about one kind of letter from one sender, newest first."""

    items: list[TaxItem] = field(default_factory=list)


@dataclass(frozen=True)
class Rule:
    """What the last answers agree on: a group, or ``out`` for letters that were suggested for one of ``asked``."""

    out: bool
    category: str = ""
    purpose: str | None = None
    asked: frozenset[str] = frozenset()


def details_of(ai_metadata: Any) -> dict[str, Any]:
    """Return the stored details of a document as a dict."""
    try:
        data = json.loads(ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def sender_of(details: dict[str, Any]) -> str:
    """Return the sender as the page shows it, or an empty text."""
    for key in ("correspondent", "absender"):
        value = str(details.get(key) or "").strip()
        if value and value.lower() != "unknown":
            return value
    return ""


def similar_key(details: dict[str, Any], place: Any = None) -> str:
    """Return the same text for letters of one kind from one sender about one property; empty without a sender.

    The same company may work in a rented flat and at home, and that counts differently.
    """
    sender = provider_key(sender_of(details))
    kind = provider_key(str(details.get("kommunikationsart") or details.get("document_type") or ""))
    return "|".join([sender, kind, *([str(place)] if place else [])]) if len(sender) >= 3 else ""


def _same(column: Any, value: str | None) -> Any:
    return column.is_(None) if value is None else column == value


def answered(db: Session, owner_id: str | None, person: str | None) -> list[tuple[TaxItem, str]]:
    """Return what a person decided about their entries, the latest answer first, with the details of the letters."""
    rows = (
        db.query(TaxItem, FileRecord.ai_metadata)
        .join(FileRecord, TaxItem.file_id == FileRecord.id)
        .filter(
            _same(TaxItem.owner_id, owner_id),
            _same(TaxItem.person_owner_id, person),
            TaxItem.source == "user",
            TaxItem.status.in_(("confirmed", "rejected")),
        )
        .order_by(TaxItem.updated_at.desc(), TaxItem.id.desc())
        .all()
    )
    return [(item, metadata) for item, metadata in rows]


def _rule(items: list[TaxItem]) -> Rule | None:
    if len(items) < MIN_ANSWERS:
        return None
    if all(item.status == "rejected" for item in items):
        # "No" was said to a group. It says nothing about a letter that is now suggested for another one.
        return Rule(out=True, asked=frozenset(str(item.category) for item in items))
    groups = {str(item.category) for item in items if item.status == "confirmed"}
    if len(groups) != 1 or any(item.status == "rejected" for item in items):
        return None
    category = groups.pop()
    purposes = {item.purpose for item in items}
    return Rule(out=False, category=category, purpose=purposes.pop() if len(purposes) == 1 else None)


def rules_from(answers: Iterable[tuple[TaxItem, str]]) -> dict[str, Rule]:
    """Return the rule for each kind of letter (and property) on which the last answers agree."""
    seen: dict[str, _Answers] = {}
    for item, metadata in answers:
        if key := similar_key(details_of(metadata), item.project_label):
            latest = seen.setdefault(key, _Answers())
            if len(latest.items) < LAST_ANSWERS:
                latest.items.append(item)
    return {key: rule for key, latest in seen.items() if (rule := _rule(latest.items))}


def set_group(item: TaxItem, category: str, purpose: str | None = None) -> None:
    """Put an entry into another group and remember what the model had said first."""
    if item.category != category:
        if item.source == "ai":
            item.first_category = item.first_category or item.category
        item.category = category
        item.purpose = purpose or default_purpose(category) or item.purpose
    elif purpose:
        item.purpose = purpose
    if category != "travel":
        item.travel_kind = None


def forget_advice(item: TaxItem) -> None:
    """Back to the first suggestion."""
    if item.first_category:
        set_group(item, str(item.first_category))
    settle(item)


def settle(item: TaxItem) -> None:
    """The person has answered: the advice is used up. The first suggestion stays, as an example for the AI."""
    item.advice = item.advice_reason = None
    item.advice_out = False


def advise(item: TaxItem, details: dict[str, Any], rules: dict[str, Rule]) -> None:
    """Let the rules speak about one open suggestion; without a rule an earlier one no longer counts."""
    rule = rules.get(similar_key(details, item.project_label))
    first = str(item.first_category or item.category)
    if rule is not None and not rule.out and first == INCOME:
        rule = None  # an invoice the person wrote is recognised by its sender; older answers do not make it a cost
    if rule is not None and (not rule.out or first in rule.asked):
        if rule.out:
            forget_advice(item)
        else:
            set_group(item, rule.category, rule.purpose)
        item.advice, item.advice_out, item.advice_reason = BY_ANSWERS, rule.out, None
    elif item.advice == BY_ANSWERS:
        forget_advice(item)


def open_suggestions(db: Session, owner_id: str | None, person: str | None) -> list[tuple[TaxItem, str]]:
    """Return the entries the model suggested and nobody decided about, with the details of the letters."""
    rows = (
        db.query(TaxItem, FileRecord.ai_metadata)
        .join(FileRecord, TaxItem.file_id == FileRecord.id)
        .filter(
            _same(TaxItem.owner_id, owner_id),
            _same(TaxItem.person_owner_id, person),
            TaxItem.source == "ai",
            TaxItem.status == "suggested",
            FileRecord.deleted_at.is_(None),
        )
        .order_by(TaxItem.category, TaxItem.id)
        .all()
    )
    return [(item, metadata) for item, metadata in rows]


def look_again(db: Session, owner_id: str | None, person: str | None) -> None:
    """Compare every open suggestion of a person with their answers. The caller commits."""
    waiting = open_suggestions(db, owner_id, person)
    if waiting:
        rules = rules_from(answered(db, owner_id, person))
        for item, metadata in waiting:
            advise(item, details_of(metadata), rules)


def advise_new(db: Session, items: list[TaxItem], details: dict[str, Any]) -> None:
    """Let earlier answers speak about the suggestions for a letter that was just read. The caller commits."""
    if not similar_key(details):
        return
    for item in items:
        if item.status == "suggested":
            advise(item, details, rules_from(answered(db, item.owner_id, item.person_owner_id)))

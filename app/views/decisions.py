"""Decision cards: every open question on one card, answered with one tap, in both interfaces.

The browser sends an answer only when the time to take it back is over, because some answers hand a letter over, file
it or let a sender in. See ``frontend/static/js/decision-cards.js``. Similar questions share one card (#1931); its answer
is sent at once, because all of them can be reopened afterwards.
"""

from collections import Counter
from datetime import timezone
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session, defer

from app.models import AttentionItem, DocumentReference, FileRecord
from app.utils.attention_feed import feed_entry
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
    KINDS,
    OPEN_WEB,
    context_of,
    describe,
    document_name,
    is_sensitive,
    later_options,
    visible_items,
    web_url,
    without_later,
)
from app.utils.decision_cards import group_card_details, sender_of
from app.utils.features import feature_enabled
from app.utils.i18n import detect_language, format_date, format_number, translate
from app.utils.matter_rules import passage
from app.utils.question_groups import group_items, senders
from app.utils.user_scope import apply_owner_filter, get_current_owner_id
from app.views.start_tasks import DECISIONS_PATH as CARDS_PATH
from app.views.start_tasks import MAIL_ADDRESS_PATH

CARDS_AT_ONCE = 10

LIST_PATHS = {
    KIND_REVIEW: "/attention/review",
    KIND_SPLIT: "/files/splits",
    KIND_DELIVERY: "/attention/delivery",
    KIND_FACT_DUE: "/upcoming",
    KIND_AGENT_QUESTION: "/attention/questions",
    KIND_MAIL: MAIL_ADDRESS_PATH,
    KIND_EMERGENCY: "/account/emergency-folder",
}
"""Where the same kind of question can be worked through as a list."""


def _look(kind: str, file_id: int, url: str) -> str:
    """Return the page that shows the document of a question; the page of the stacks can open the right one."""
    return f"{url}?scan={file_id}" if kind == KIND_SPLIT else f"/files/{file_id}"


def _card(entry: dict[str, Any], locale: str) -> dict[str, Any]:
    """Return what the template shows of one question."""
    options = without_later(entry["options"])
    for option in options:
        if option["key"] == OPEN_WEB:
            option["label"] = translate(f"decision_cards.open.{entry['kind']}", locale)
            option["href"] = entry["url"]
    # Whoever gives a letter to somebody may not be able to open it.
    can_look = bool(entry["file_id"]) and entry["kind"] != KIND_ASSIGN
    return {
        **entry,
        "options": options,
        "look": _look(entry["kind"], entry["file_id"], entry["url"]) if can_look else None,
    }


def _two_letters(db: Session, request: Request, item: AttentionItem, locale: str) -> list[dict[str, Any]]:
    """Return both letters of a question about a matter, the older one first, or nothing if one may not be seen."""
    context = context_of(item)
    ids = [int(item.file_id or 0), int(context.get("other") or 0)]
    records = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id.in_(ids)), request).all()
    if len(records) != 2:
        return []
    keys = [str(key) for key in context.get("keys") or []]
    days = {
        int(row.file_id): row.letter_date
        for row in db.query(DocumentReference.file_id, DocumentReference.letter_date).filter(
            DocumentReference.file_id.in_(ids), DocumentReference.value_key.in_(keys)
        )
    }
    letters = []
    for record in sorted(records, key=lambda one: (str(days.get(int(one.id)) or ""), int(one.id))):
        day = days.get(int(record.id))
        letters.append(
            {
                "id": int(record.id),
                "title": document_name(record),
                "sender": sender_of(record),
                "date": format_date(day, locale) if day else None,
                "thumbnail": not is_sensitive(record),
                "passage": passage(str(record.ocr_text or ""), keys),
            }
        )
    return letters


def _single_card(db: Session, request: Request, item: AttentionItem, locale: str) -> dict[str, Any]:
    """Return what the template shows of one question; whether two letters belong together needs both of them."""
    card = _card(feed_entry(db, item, locale), locale)
    if item.kind == KIND_MATTER and (letters := _two_letters(db, request, item, locale)):
        card.update(letters=letters, background="")
        if not context_of(item).get("matters"):
            card["question"] = translate("decision_cards.matter.question", locale)
    return card


def _group_card(db: Session, items: list[AttentionItem], locale: str) -> dict[str, Any]:
    """Return what the template shows of many similar questions.

    A document that would be recommended for a closer look on its own card starts without a tick.
    """
    first, kind = items[0], str(items[0].kind)
    query = db.query(FileRecord).options(defer(FileRecord.ocr_text))
    records = {int(record.id): record for record in query.filter(FileRecord.id.in_([i.file_id for i in items]))}
    rows = []
    for item, details in zip(items, group_card_details(db, items, records, locale), strict=True):
        record = records.get(int(item.file_id or 0))
        if record is None:
            continue  # went to the trash a moment ago
        rows.append(
            {
                "id": item.id,
                "title": document_name(record),
                "background": details.background,
                "note": details.reason,
                "ticked": details.recommended != OPEN_WEB,
                "look": _look(kind, int(record.id), web_url(item)),
            }
        )
    options = [option for option in without_later(describe(db, first, locale)[1]) if option["key"] != OPEN_WEB]
    sender = next((name for record in records.values() if (name := sender_of(record))), "")
    return {
        "id": first.id,
        "kind": kind,
        "rows": rows,
        "ticked": sum(row["ticked"] for row in rows),
        "question": translate(f"decision_cards.group.question_{kind}", locale, count=len(rows), sender=sender[:80]),
        "options": [
            {**option, "consequence": translate(f"decision_cards.group.{option['key']}", locale)} for option in options
        ],
        "later": later_options(locale),
    }


def _newest_letter_first(db: Session, items: list[AttentionItem]) -> list[AttentionItem]:
    """Sort *items* by when their letter arrived, the newest first; a question without a letter counts from its own day."""
    ids = {int(item.file_id) for item in items if item.file_id}
    rows = db.query(FileRecord.id, FileRecord.created_at).filter(FileRecord.id.in_(ids)).all() if ids else []
    arrived = {int(row.id): row.created_at for row in rows}

    def when(item: AttentionItem) -> float:
        moment = arrived.get(int(item.file_id or 0)) or item.created_at
        if moment is None:
            return 0.0
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()

    return sorted(items, key=lambda item: (when(item), int(item.id)), reverse=True)


def _by_urgency(groups: list[list[AttentionItem]], first: int | None) -> list[list[AttentionItem]]:
    """Sort the cards: the question *first*, what is due by its date, matters, then the rest in the order it came in.

    Only a few questions about matters are open at once and the others wait for them, so they do not queue up behind
    the letters.
    """

    def urgency(group: list[AttentionItem]) -> tuple[bool, bool, float, bool]:
        item = group[0]
        due = item.due_at
        moment = (due if due.tzinfo else due.replace(tzinfo=timezone.utc)).timestamp() if due else 0.0
        return item.id != first, due is None, moment, item.kind != KIND_MATTER

    return sorted(groups, key=urgency)  # stable


def _kinds(counts: Counter[str], locale: str) -> list[dict[str, Any]]:
    """Return how many questions of each kind are open, the largest number first."""
    return [
        {"kind": kind, "label": translate(f"decision_cards.kind.{kind}", locale), "count": count}
        for kind, count in counts.most_common()
        if count
    ]


def decisions_context(db: Session, request: Request, kind: str | None, first: int | None) -> dict[str, Any]:
    """Return the first cards, optionally of one *kind* only or with the question *first* before all others."""
    locale = detect_language(request)
    items = visible_items(db, get_current_owner_id(request), limit=None)
    kind = kind if kind in KINDS else None
    chosen = [item for item in items if kind is None or item.kind == kind]
    counts = Counter(str(item.kind) for item in items)
    groups = group_items(_newest_letter_first(db, chosen), senders(db, chosen), alone=first)
    shown = _by_urgency(groups, first)[:CARDS_AT_ONCE]
    list_path = LIST_PATHS.get(kind or "")
    if kind == KIND_FACT_DUE and not feature_enabled("tax_and_deadlines"):
        list_path = None
    return {
        "request": request,
        "cards": [
            _group_card(db, group, locale) if len(group) > 1 else _single_card(db, request, group[0], locale)
            for group in shown
        ],
        "total": len(chosen),
        "everything": len(items),
        "kinds": _kinds(counts, locale),
        "locale": locale,
        "number": lambda count: format_number(count, locale),
        "others": len(items) - counts[kind] if kind else 0,
        "kind": kind,
        "list_path": list_path,
        "cards_path": CARDS_PATH,
    }

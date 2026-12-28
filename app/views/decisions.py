"""Decision cards: every open question on one card, answered with one tap, in both interfaces.

The browser sends an answer only when the time to take it back is over, because some answers hand a letter over, file
it or let a sender in. See ``frontend/static/js/decision-cards.js``. Similar questions share one card (#1931); its answer
is sent at once, because all of them can be reopened afterwards.
"""

from collections import Counter
from collections.abc import Collection
from datetime import date
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from sqlalchemy.orm import Session, defer

from app.config import settings
from app.models import (
    FILE_SHARE_ROLE_EDITOR,
    AttentionItem,
    DocumentFact,
    DocumentReference,
    FileRecord,
)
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
    later_options,
    visible_items,
    web_url,
    without_later,
)
from app.utils.decision_cards import group_card_details, sender_of
from app.utils.features import feature_enabled
from app.utils.i18n import detect_language, format_date, translate
from app.utils.matter_rules import passage
from app.utils.question_groups import group_items, senders
from app.utils.question_levels import LEVEL_WAIT, LEVELS, ROUND_SIZE, rank_questions
from app.utils.trash import retention_days
from app.utils.trashed_copies import find_places
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, get_file_role, has_file_role
from app.views.decision_delivery import ways_out
from app.views.start_tasks import DECISIONS_PATH as CARDS_PATH
from app.views.start_tasks import MAIL_ADDRESS_PATH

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

DELIVERY_PATH = LIST_PATHS[KIND_DELIVERY]

_MAY_BE_JUNK = frozenset({KIND_REVIEW, KIND_SPLIT, KIND_DELIVERY, KIND_FACT_DUE})
"""Questions about one document of one's own, which may turn out not to be worth an answer."""


def _look(kind: str, file_id: int, url: str) -> str:
    """Return the page that shows the document of a question; for a stack that is the page where it is cut."""
    return url if kind == KIND_SPLIT else f"/files/{file_id}"


def _card(entry: dict[str, Any], locale: str) -> dict[str, Any]:
    """Return what the template shows of one question."""
    options = without_later(entry["options"])
    for option in options:
        if option["key"] == OPEN_WEB:
            option["label"] = translate(f"decision_cards.open.{entry['kind']}", locale)
            option["href"] = entry["url"]
            if entry["kind"] == KIND_DELIVERY:
                # The card says what went wrong; that page has the ways around it.
                option["href"] = DELIVERY_PATH
                option["consequence"] = translate("decision_cards.delivery.list", locale)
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
    if item.kind == KIND_DELIVERY and (found := ways_out(db, request, item, card["problems"], locale)):
        card.update(found)
    if item.kind == KIND_SPLIT and card["parts"]:
        card["options"].append(_other_cut(card["url"], locale))
    if item.kind == KIND_FACT_DUE and (paying := _pay(db, item, locale)):
        card["options"].insert(0, paying)
    card["trash"] = _trash(db, request, item, locale)
    if item.kind == KIND_REVIEW and _may_edit(db, request, item):
        # The details are corrected on the card, so nobody is sent to the document for that.
        card["options"] = [option for option in card["options"] if option["key"] != OPEN_WEB]
        doubtful = [one for one in card["fields"] if one["doubt"]]
        # A photo has nothing to correct, so its empty fields stay folded.
        card["asked"] = doubtful or ([] if card["recommended"] == "ok" else card["fields"])
        if any(one["doubt"] for one in card["fields"]) and not all(one["doubt"] for one in card["fields"]):
            card["reason"] = ""  # each doubtful detail says it itself
        card["others"] = [one for one in card["fields"] if one not in card["asked"]]
        card["background"] = " · ".join(
            f"{one['label']}: {_shown(one, locale)}" for one in card["others"] if one["value"]
        )
    return card


def _other_cut(url: str, locale: str) -> dict[str, Any]:
    """Return the answer for a stack that is cut in the wrong places."""
    label = translate("decision_cards.split.other", locale)
    return {
        "key": OPEN_WEB,
        "label": label,
        "consequence": translate("decision_cards.split.other_text", locale),
        "href": url,
    }


def _pay(db: Session, item: AttentionItem, locale: str) -> dict[str, Any] | None:
    """Return the way to the code for the banking app, when the letter names an account to pay to."""
    fact = db.get(DocumentFact, context_of(item).get("fact_id") or 0)
    if fact is None or fact.kind != "payment_due" or not fact.iban or not feature_enabled("tax_and_deadlines"):
        return None
    return {
        "key": "pay",
        "label": translate("next.upcoming.pay", locale),
        "consequence": translate("decision_cards.fact_due.pay", locale),
        "href": f"/upcoming?pay={fact.id}",
    }


def _trash(db: Session, request: Request, item: AttentionItem, locale: str) -> dict[str, Any] | None:
    """Return the way out for a document that is not worth keeping, if the reader may delete it (#1706)."""
    if item.kind not in _MAY_BE_JUNK or not settings.allow_file_delete:
        return None
    record = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id == item.file_id).first()
    if record is None or record.legal_hold or get_file_role(record, get_current_owner_id(request), db) != "owner":
        return None
    found = find_places(db, [record])
    places, days = ", ".join(found.names), retention_days()

    def way(label: str, said: str, note: str = "", copies: bool = False) -> dict[str, Any]:
        return {
            "label": translate(label, locale),
            "note": translate(note, locale, places=places) if note else "",
            "send": {
                "path": f"/api/files/{record.id}?copies={str(copies).lower()}",
                "method": "DELETE",
                "said": translate(said, locale, days=days, places=places),
            },
        }

    text = [translate("decision_cards.trash.text", locale, days=days)]
    if found.staying:
        text.append(translate("delete_document.staying", locale, places=", ".join(found.staying)))
    if found.others:
        text.append(translate("delete_document.others", locale))
    here = "decision_cards.trash.said"
    if not places:
        return {"text": " ".join(text), "ways": [way("decision_cards.trash.label", here)]}
    return {
        "text": " ".join(text),
        "ways": [
            way(
                "delete_document.everywhere",
                "decision_cards.trash.said_everywhere",
                "delete_document.everywhere_text",
                copies=True,
            ),
            way("delete_document.only_here", here, "delete_document.only_here_text"),
        ],
    }


def _shown(one: dict[str, str], locale: str) -> str:
    return format_date(date.fromisoformat(one["value"]), locale) if one["key"] == "date" else one["value"]


def _may_edit(db: Session, request: Request, item: AttentionItem) -> bool:
    """Whether the reader may correct the document; the answer of ``PATCH /api/files/{id}/metadata`` is the same."""
    record = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id == item.file_id).first()
    return record is not None and has_file_role(
        record, get_current_owner_id(request), db, minimum_role=FILE_SHARE_ROLE_EDITOR
    )


def _group_card(db: Session, items: list[AttentionItem], locale: str) -> dict[str, Any]:
    """Return what the template shows of many similar questions.

    A document that would be recommended for a closer look on its own card starts without a tick.
    """
    first, kind = items[0], str(items[0].kind)
    query = db.query(FileRecord)
    if kind != KIND_REVIEW:  # only there the details are compared with the text
        query = query.options(defer(FileRecord.ocr_text))
    records = {int(record.id): record for record in query.filter(FileRecord.id.in_([i.file_id for i in items]))}
    rows = []
    for item, details in zip(items, group_card_details(db, items, records, locale), strict=True):
        record = records.get(int(item.file_id or 0))
        if record is None:
            continue  # went to the trash a moment ago
        rows.append(
            {
                "id": item.id,
                "file_id": int(record.id),
                "title": document_name(record),
                "background": details.background,
                "note": details.reason,
                "ticked": details.recommended != OPEN_WEB,
                "look": _look(kind, int(record.id), web_url(item)),
            }
        )
    options = [
        # The words of the first question need not fit the others.
        {**option, "label": translate(f"attention_items.option.{option['key']}", locale)}
        for option in without_later(describe(db, first, locale)[1])
        if option["key"] != OPEN_WEB
    ]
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


def _tapped_first(groups: list[list[AttentionItem]], first: int | None) -> list[list[AttentionItem]]:
    """Put the question *first* (a tapped notification) before all others; the rest is in order already."""
    return sorted(groups, key=lambda group: group[0].id != first)  # stable


def _worth(group: list[AttentionItem], known: dict[int, str]) -> int:
    """Return the place of a card among those that can wait: first where one answer gets the most done."""
    if group[0].kind == KIND_DELIVERY:
        return 0  # a document is missing where the person expects it
    if len(group) > 1:
        return 1  # one answer settles many
    if group[0].kind == KIND_SPLIT:
        return 2  # letters nobody finds on their own
    return 3 if int(group[0].file_id or 0) in known else 4  # last what has no sender, mostly photos


def decisions_context(
    db: Session, request: Request, kind: str | None, first: int | None, shown: Collection[int] = ()
) -> dict[str, Any]:
    """Return one round of cards, optionally of one *kind* only or with the question *first* before all others.

    Questions that can wait fill the round up after those that cannot. *shown* are the questions that are already on the
    page, for the next round below them. They are named and not counted, because the list changes in the meantime: what
    has just arrived comes first in the next round. How many are left altogether is never said.
    """
    locale = detect_language(request)
    ranked = rank_questions(db, visible_items(db, get_current_owner_id(request), limit=None))
    levels = {int(one.item.id): one.level for one in ranked}
    kind = kind if kind in KINDS else None
    chosen = [one.item for one in ranked if kind is None or one.item.kind == kind]
    fresh = [item for item in chosen if item.id not in shown]
    counts = Counter(str(one.item.kind) for one in ranked)
    known = senders(db, fresh)
    groups: list[list[AttentionItem]] = []
    # A group must not carry old questions to the top, so only questions of the same level share a card.
    for level in LEVELS:
        same = group_items([item for item in fresh if levels[int(item.id)] == level], known, alone=first)
        groups += sorted(same, key=lambda group: _worth(group, known)) if level == LEVEL_WAIT else same
    rest = _tapped_first(groups, first)
    list_path = LIST_PATHS.get(kind or "")
    if kind == KIND_FACT_DUE and not feature_enabled("tax_and_deadlines"):
        list_path = None
    cards = []
    for group in rest[:ROUND_SIZE]:
        card = _group_card(db, group, locale) if len(group) > 1 else _single_card(db, request, group[0], locale)
        cards.append({**card, "level": levels[int(group[0].id)]})
    on_page = sorted({*shown, *(int(item.id) for group in rest[:ROUND_SIZE] for item in group)})
    again = {"kind": kind, "first": first, "shown": ",".join(map(str, on_page))}
    return {
        "request": request,
        "cards": cards,
        "following": min(len(rest) - len(cards), ROUND_SIZE),
        "kinds": [(one, translate(f"decision_cards.kind.{one}", locale)) for one, _ in counts.most_common()],
        "locale": locale,
        "others": kind is not None and len(ranked) > len(chosen),
        "kind": kind,
        "list_path": list_path,
        "cards_path": CARDS_PATH,
        "next_path": f"{CARDS_PATH}?{urlencode({key: value for key, value in again.items() if value}, safe=',')}",
    }

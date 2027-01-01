"""Open questions as the app shows them: a conversation, and the notification that starts it (#1588).

The feed names documents, because it needs a sign-in. A push does not: it says which question it is about, so
that the app can open or answer it, but never what the document is.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord, UserIntegration
from app.utils.attention_items import (
    DISMISS,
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
    LATER_DAYS,
    OPEN_WEB,
    STATE_OPEN,
    context_of,
    describe,
    document_name,
    is_sensitive,
    item_to_dict,
    options_of,
    web_url,
)
from app.utils.decision_cards import MAX_PARTS, card_details
from app.utils.document_summary import destination_label
from app.utils.i18n import translate
from app.utils.question_levels import LEVELS

#: Kinds whose answers are always the same, so that the app can put them on the notification itself.
CATEGORY_KINDS = frozenset({KIND_REVIEW, KIND_SPLIT, KIND_DELIVERY, KIND_FACT_DUE})
#: Kinds that no other count of the work-list summary contains.
UNCOUNTED_KINDS = frozenset(
    {KIND_SPLIT, KIND_ASSIGN, KIND_FACT_DUE, KIND_EMERGENCY, KIND_MATTER, KIND_LETTER, KIND_DUPLICATE}
)


def feed_entry(db: Session, item: AttentionItem, locale: str | None) -> dict[str, Any]:
    """The item for a signed-in person, in their language.

    ``thumbnail`` tells whether to show a picture of the first page. The reader is signed in and may open the document,
    so that includes private and sensitive ones; mails, links and notifications never carry a picture. Whoever only
    decides who gets a letter may not be able to open it and sees a sensitive one without its picture.
    ``web_only`` that the answer is given on the web page, which shows what it does to a tax entry. ``consequence`` of
    every answer, ``background``, ``recommended`` and ``reason`` are what a decision card shows around the question.
    """
    question, options = describe(db, item, locale)
    record = db.get(FileRecord, item.file_id) if item.file_id else None
    card = card_details(db, item, record, locale)
    return {
        **item_to_dict(item, locale),
        "question": question,
        "options": [
            {
                **option,
                "label": card.labels.get(option["key"], option["label"]),
                "consequence": card.consequences.get(option["key"], ""),
            }
            for option in options
            if option["key"] not in card.futile
        ],
        "document": document_name(record) if record is not None else "",
        "background": card.background,
        "recommended": card.recommended,
        "reason": card.reason,
        "fields": card.fields,
        "problems": card.problems,
        "lines": card.lines,
        "parts": card.parts[:MAX_PARTS],
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "thumbnail": record is not None and (item.kind != KIND_ASSIGN or not is_sensitive(record)),
        "web_only": item.kind == KIND_AGENT_QUESTION and bool(context_of(item).get("tax_item_id")),
    }


def in_order(
    items: list[AttentionItem], levels: dict[int, str], *, oldest: bool, first: int | None
) -> list[AttentionItem]:
    """Sort *items* for the conversation: the oldest question of the most urgent level first.

    The question *first* (a tapped push) comes before all others.
    """
    if oldest:
        items = sorted(items, key=lambda item: (LEVELS.index(levels[int(item.id)]), int(item.id)))
    return sorted(items, key=lambda item: item.id != first)  # stable


def destination_names(db: Session, item: AttentionItem, steps: list[str]) -> str:
    """The names of the owner's destinations behind *steps*."""
    own = {
        int(row.id): str(row.name)
        for row in db.query(UserIntegration.id, UserIntegration.name).filter(UserIntegration.owner_id == item.owner_id)
    }
    names = [destination_label(step.removeprefix("upload_to_"), own) for step in steps]
    return ", ".join(dict.fromkeys(name for name in names if name))


def confirmation(
    db: Session, item: AttentionItem, answer_key: str, result: dict[str, Any], locale: str | None
) -> str | None:
    """One short sentence about what the answer did; ``None`` for an answer that did nothing (``open_web``)."""

    def say(key: str, **values: Any) -> str:
        return translate(f"attention_feed.{key}", locale, **values)

    if answer_key == OPEN_WEB:
        return None
    if answer_key in LATER_DAYS:
        return say(answer_key)
    if result.get("snooze_until"):
        return say("later_3d")  # "remind_3d", the older key for the same
    if item.kind == KIND_DELIVERY:
        steps = [str(step) for step in result.get("queued") or []]
        if not steps:
            return say("delivery_failed")
        names = destination_names(db, item, steps)
        return say("delivery", destination=names) if names else say("delivery_unnamed")
    if item.kind == KIND_ASSIGN:
        name = next((option.get("label", "") for option in options_of(item) if option["key"] == answer_key), "")
        return say("assign", name=name)
    if item.kind == KIND_AGENT_QUESTION:
        return say("dismissed" if answer_key == DISMISS else "agent")
    if item.kind == KIND_SPLIT and result.get("splitting"):
        return say("split_started", count=result["splitting"])
    if item.kind == KIND_MAIL and answer_key == "reject":
        return say("mail_rejected")
    if item.kind == KIND_FACT_DUE and answer_key == DROP:
        return say("fact_dropped")
    if item.kind == KIND_MATTER and answer_key == "matter_no":
        return say("matter_no")
    if item.kind == KIND_DUPLICATE:
        return say(f"duplicate_{answer_key}")
    return say(item.kind)


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------


def open_item_for(db: Session, owner_id: str, kind: str, file_id: int | None) -> AttentionItem | None:
    """The open question of *kind* about one document of *owner_id*."""
    if file_id is None:
        return None
    return (
        db.query(AttentionItem)
        .filter(
            AttentionItem.owner_id == owner_id,
            AttentionItem.kind == kind,
            AttentionItem.file_id == file_id,
            AttentionItem.state == STATE_OPEN,
        )
        .order_by(AttentionItem.id.desc())
        .first()
    )


def is_only_new_item(db: Session, item: AttentionItem, window: dt.timedelta, now: dt.datetime | None = None) -> bool:
    """Whether *item* is the one question its owner got within *window*."""
    since = (now or dt.datetime.now(dt.timezone.utc)) - window
    new = (
        db.query(AttentionItem.id)
        .filter(
            AttentionItem.owner_id == item.owner_id,
            AttentionItem.state == STATE_OPEN,
            AttentionItem.created_at >= since,
        )
        .limit(2)
        .all()
    )
    return [row.id for row in new] == [item.id]


def push_data(item: AttentionItem) -> dict[str, Any]:
    """What a push says about its question: where to find it, nothing about the document."""
    return {"item_id": item.id, "kind": item.kind, "url": web_url(item)}


def push_category(db: Session, item: AttentionItem) -> str | None:
    """The set of answer buttons for the notification; the app registers one per kind.

    None when one of its answers could not help: the tap opens the question with what does.
    """
    if item.kind not in CATEGORY_KINDS:
        return None
    if item.kind == KIND_DELIVERY and card_details(db, item, db.get(FileRecord, item.file_id), None).futile:
        return None
    return f"attention_{item.kind}"

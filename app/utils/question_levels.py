"""How urgent an open question is, and the round of at most 10 that a person is asked at once.

Every open question has one of three levels:

* **now**: something happens if nobody answers. It has a date, a person waits for a letter, or a mail or a document is held back.
* **important**: it is about post that arrived lately, somebody asked it on purpose, or it was put off until today.
* **wait**: everything else, mostly old documents of an archive and photos without anything to check.

Only the first two are ever counted, mailed or pushed, and never more than :data:`ROUND_SIZE` at once. The rest stays
open and can be worked through at ``/attention/cards?level=wait``. The level is worked out when it is needed and never
stored, so nothing here changes a question or its document.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy import case
from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord
from app.utils.attention_items import (
    KIND_AGENT_QUESTION,
    KIND_ASSIGN,
    KIND_DUPLICATE,
    KIND_EMERGENCY,
    KIND_LETTER,
    KIND_MAIL,
    KIND_MATTER,
    KIND_REVIEW,
    visible_items,
)
from app.utils.protection import clean_value, document_date, metadata_of

LEVEL_NOW = "now"
LEVEL_IMPORTANT = "important"
LEVEL_WAIT = "wait"
LEVELS = (LEVEL_NOW, LEVEL_IMPORTANT, LEVEL_WAIT)

#: How many questions a person gets at once (Christian wants blocks of ten he can finish): on the cards, on the start page, in the app and in the daily mail.
ROUND_SIZE = 10

#: A document counts as new post for this long after it arrived.
FRESH_DAYS = 14
#: A letter that is recent itself (:data:`RECENT_LETTER_DAYS`) does so for longer.
FRESH_LETTER_DAYS = 30
RECENT_LETTER_DAYS = 90
#: The details of an older letter are not worth a question, even if it was scanned today.
OLD_LETTER_DAYS = 365

_NOW_KINDS = frozenset({KIND_ASSIGN, KIND_MAIL, KIND_EMERGENCY, KIND_LETTER, KIND_DUPLICATE})
_ON_PURPOSE = frozenset({KIND_AGENT_QUESTION, KIND_MATTER})


@dataclass(frozen=True)
class Ranked:
    """An open question and how urgent it is."""

    item: AttentionItem
    level: str


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _is_new_post(kind: str, record: Any, arrived: dt.datetime, now: dt.datetime) -> bool:
    """Whether a question about this document, which arrived within the last weeks, is worth asking now."""
    day = document_date(record)
    if kind == KIND_REVIEW:
        if day is not None and day < now.date() - dt.timedelta(days=OLD_LETTER_DAYS):
            return False
        details = metadata_of(record)
        if details.get("image_description") and day is None and clean_value(details.get("absender")) is None:
            return False  # a photo: it has no sender and no date that could be checked
    if arrived >= now - dt.timedelta(days=FRESH_DAYS):
        return True
    return day is not None and day >= now.date() - dt.timedelta(days=RECENT_LETTER_DAYS)


def rank_questions(db: Session, items: list[AttentionItem], now: dt.datetime | None = None) -> list[Ranked]:
    """Return *items* with their level, the most urgent first.

    Within a level: what is due by its date, then questions about matters, then the letter that arrived last. A question
    without a letter counts from its own day.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    ids = {int(item.file_id) for item in items if item.file_id}
    since = now - dt.timedelta(days=FRESH_LETTER_DAYS)
    # Only the details of recent documents matter, so an archive with thousands of questions stays quick.
    details = case((FileRecord.created_at >= since, FileRecord.ai_metadata)).label("ai_metadata")
    query = db.query(FileRecord.id, FileRecord.created_at, details).filter(FileRecord.id.in_(ids))
    records = {int(row.id): row for row in query} if ids else {}
    arrived = {file_id: _aware(row.created_at) for file_id, row in records.items() if row.created_at}

    def level(item: AttentionItem) -> str:
        if item.due_at is not None or item.kind in _NOW_KINDS:
            return LEVEL_NOW
        if item.kind in _ON_PURPOSE or item.snooze_until is not None:
            return LEVEL_IMPORTANT
        file_id = int(item.file_id or 0)
        day = arrived.get(file_id)
        if day is not None and day >= since and _is_new_post(str(item.kind), records[file_id], day, now):
            return LEVEL_IMPORTANT
        return LEVEL_WAIT

    def order(one: Ranked) -> tuple[int, bool, float, bool, float, int]:
        item = one.item
        moment = arrived.get(int(item.file_id or 0)) or (_aware(item.created_at) if item.created_at else None)
        return (
            LEVELS.index(one.level),
            item.due_at is None,
            _aware(item.due_at).timestamp() if item.due_at else 0.0,
            item.kind != KIND_MATTER,
            -moment.timestamp() if moment else 0.0,
            -int(item.id),
        )

    return sorted((Ranked(item, level(item)) for item in items), key=order)


def asked(ranked: list[Ranked]) -> list[AttentionItem]:
    """Return the questions a person is asked, without those that can wait; there may be more than one round."""
    return [one.item for one in ranked if one.level != LEVEL_WAIT]


def current_round(db: Session, owner_id: str | None, now: dt.datetime | None = None) -> list[AttentionItem]:
    """Return the at most :data:`ROUND_SIZE` most urgent questions of *owner_id*, without those that can wait."""
    return asked(rank_questions(db, visible_items(db, owner_id, now=now, limit=None), now))[:ROUND_SIZE]

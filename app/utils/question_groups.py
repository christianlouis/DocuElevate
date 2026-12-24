"""Many similar questions, one answer (#1931).

Open questions of the same kind, with the same answers and about letters of the same sender form a group. Every item of
a group is answered and reopened through :mod:`app.utils.attention_items`, one by one, so the permission check, the
action and the way back are those of a single question. Only kinds whose answers can be taken back form groups.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord
from app.utils.attention_items import (
    OPEN_WEB,
    REVERSIBLE_KINDS,
    AlreadyAnswered,
    AttentionError,
    InvalidOption,
    NotAllowed,
    NotFound,
    answer_question,
    can_answer,
    document_name,
    options_of,
    undo_answer,
)
from app.utils.decision_cards import sender_of

logger = logging.getLogger(__name__)

#: How many questions one request answers or reopens at most, and so how many one card holds.
MAX_GROUP = 200


@dataclass
class GroupResult:
    """What became of each question of a group."""

    #: Answered, or open again after taking the answer back.
    done: list[int] = field(default_factory=list)
    #: Already settled somewhere else, so there was nothing left to do.
    settled: list[int] = field(default_factory=list)
    #: Not changed. ``title`` is empty for a question that does not exist or belongs to somebody else.
    failed: list[dict[str, Any]] = field(default_factory=list)
    #: How many of the answered scans are split in a moment (:mod:`app.utils.split_start`).
    splitting: int = 0


def senders(db: Session, items: Iterable[AttentionItem]) -> dict[int, str]:
    """Return who sent the documents of those *items* that can form a group, by document id."""
    wanted = {int(item.file_id) for item in items if item.file_id and item.kind in REVERSIBLE_KINDS}
    rows = db.query(FileRecord.id, FileRecord.ai_metadata).filter(FileRecord.id.in_(wanted)).all() if wanted else []
    return {int(row.id): sender for row in rows if (sender := sender_of(row))}


def group_items(
    items: list[AttentionItem], sender_by_file: dict[int, str], *, alone: int | None = None
) -> list[list[AttentionItem]]:
    """Put similar *items* together, in the order of their first item; everything else stays a list of one.

    Similar means: same owner, kind, answers and sender. A document without a known sender is similar to nothing. The
    question *alone* (a tapped notification) keeps its own card. A list holds at most :data:`MAX_GROUP` items.
    """
    groups: list[list[AttentionItem]] = []
    current: dict[tuple[Any, ...], list[AttentionItem]] = {}
    for item in items:
        sender = sender_by_file.get(int(item.file_id)) if item.file_id else None
        if sender is None or item.kind not in REVERSIBLE_KINDS or item.id == alone:
            groups.append([item])
            continue
        answers = frozenset(option["key"] for option in options_of(item))
        key = (item.owner_id, item.kind, answers, " ".join(sender.casefold().split()))
        if key not in current or len(current[key]) == MAX_GROUP:
            current[key] = []
            groups.append(current[key])
        current[key].append(item)
    return groups


def _each(
    db: Session, item_ids: list[int], actor: str | None, action: Callable[[AttentionItem], dict[str, Any] | None]
) -> GroupResult:
    """Run *action* for every item the actor may answer; one that fails does not stop the others."""
    result = GroupResult()
    for item_id in dict.fromkeys(item_ids):
        item = db.get(AttentionItem, item_id)
        if item is None or not can_answer(db, item, actor):
            result.failed.append({"id": item_id, "title": ""})
            continue
        record = db.get(FileRecord, item.file_id) if item.file_id else None
        title = document_name(record) if record is not None else ""
        try:
            outcome = action(item)
            result.done.append(item_id)
            result.splitting += bool(outcome and outcome.get("splitting"))
        except AlreadyAnswered:
            db.rollback()
            result.settled.append(item_id)
        except Exception as exc:  # noqa: BLE001 - the others are still to be done, and this one is reported
            db.rollback()
            if not isinstance(exc, AttentionError):
                logger.warning("Attention item %s in a group failed: %s", item_id, type(exc).__name__)
            result.failed.append({"id": item_id, "title": title})
    return result


def answer_group(db: Session, item_ids: list[int], answer_key: str, actor: str | None, channel: str) -> GroupResult:
    """Give every one of *item_ids* the same answer. Commits after each item.

    Raises :class:`InvalidOption` for ``open_web``, which answers nothing.
    """
    if answer_key == OPEN_WEB:
        raise InvalidOption(answer_key)

    def answer(item: AttentionItem) -> dict[str, Any]:
        if item.kind not in REVERSIBLE_KINDS:
            raise NotAllowed("this kind of question is answered one by one")
        return answer_question(db, int(item.id), answer_key, actor, channel)[1]

    return _each(db, item_ids, actor, answer)


def undo_group(db: Session, item_ids: list[int], actor: str | None) -> GroupResult:
    """Take the answers to *item_ids* back where that is still possible. Commits after each item."""

    def undo(item: AttentionItem) -> None:
        if item.kind not in REVERSIBLE_KINDS or not undo_answer(db, item, actor):
            raise NotFound(item.id)

    return _each(db, item_ids, actor, undo)

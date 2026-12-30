"""Tell webhooks when a question opens and when it was answered (#1589).

A question is written in the middle of other work, so its event waits in the session until that work is committed. What
is rolled back is never announced. Sending goes through :func:`app.utils.webhook.dispatch_webhook_event`, which does
nothing unless the operator switched webhooks or automation hooks on.

The payload holds no document text. Questions about private documents and those from protection level D1 on do not name
the document, because a webhook leaves DocuElevate. A waiting mail (#1557) is announced without sender and subject:
nobody has looked at it yet.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord

logger = logging.getLogger(__name__)

CREATED = "attention.created"
ANSWERED = "attention.answered"
_WAITING = "attention_events"


def _payload(db: Session, item: AttentionItem) -> dict[str, Any]:
    """Return what both events say about *item*; it needs an id, so flush before."""
    from app.utils.attention_items import (
        KIND_EMERGENCY,
        KIND_LETTER,
        KIND_MAIL,
        describe,
        is_sensitive,
        options_of,
        without_later,
    )

    record = db.get(FileRecord, item.file_id) if item.file_id else None
    hidden = item.kind in (KIND_MAIL, KIND_EMERGENCY, KIND_LETTER) or is_sensitive(record)
    return {
        "item_id": item.id,
        "kind": item.kind,
        "question": describe(db, item, None, hide_title=True)[0] if hidden else item.question,
        "options": without_later(options_of(item)),
        "file_id": item.file_id,
        "due_at": item.due_at.isoformat() if item.due_at else None,
        "owner_id": item.owner_id,
    }


def _wait(db: Session, name: str, item: AttentionItem, extra: dict[str, Any]) -> None:
    try:
        db.info.setdefault(_WAITING, []).append((name, {**_payload(db, item), **extra}))
    except Exception as exc:  # noqa: BLE001 - an event must never stop the question or its answer
        logger.warning("Could not prepare %s for item %s: %s", name, item.id, type(exc).__name__)


def announce_created(db: Session, item: AttentionItem) -> None:
    """Send ``attention.created`` for *item* once *db* commits."""
    _wait(db, CREATED, item, {})


def announce_answered(db: Session, item: AttentionItem) -> None:
    """Send ``attention.answered`` for *item* once *db* commits. The person's own words are not part of it."""
    _wait(db, ANSWERED, item, {"answer_key": item.answer_key, "answered_via": item.answered_via})


def forget(db: Session) -> None:
    """Drop the events that wait in *db*, for work that writes old questions again."""
    db.info.pop(_WAITING, None)


@event.listens_for(Session, "after_commit")
def _send(db: Session) -> None:
    if _WAITING not in db.info or db.in_nested_transaction():
        return
    from app.utils.webhook import dispatch_webhook_event

    for name, data in db.info.pop(_WAITING):
        try:
            dispatch_webhook_event(name, data)
        except Exception as exc:  # noqa: BLE001 - the change is stored already
            logger.warning("Could not send %s for item %s: %s", name, data["item_id"], type(exc).__name__)


@event.listens_for(Session, "after_rollback")
def _drop(db: Session) -> None:
    if not db.in_nested_transaction():
        forget(db)

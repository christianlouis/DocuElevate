"""Questions an assistant or script asks the user, and the answers it reads later (#1563).

A question is an :class:`~app.models.AttentionItem` of kind ``agent_question``: a text, two to four answers and
optional references (documents, one tax entry, an amount, a date, a person). The asker gives it a key, so asking
again never creates a second question and returns the answer instead. An answer may carry a decision for the
linked tax entry; it is stored there when the user picks it on the web page, which shows the decision in words.

DocuElevate stores the question, the answer and the references. It has no place for bank transactions or calendar
entries, and the asker is told not to send them.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import FILE_SHARE_ROLE_EDITOR, AttentionItem, FileRecord, TaxItem
from app.utils import attention_events
from app.utils.attention_items import (
    BY_OWNER,
    KIND_AGENT_QUESTION,
    MAX_QUESTION,
    STATE_OPEN,
    STATES,
    context_of,
    options_of,
)
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)

#: More open questions than this would bury the user; the asker has to wait for answers.
MAX_OPEN = 50
MAX_PAGE = 100

Purpose = Literal["private", "employee", "business", "rental"]


class AgentQuestionError(ValueError):
    """The question cannot be stored; the message is safe to show to the asker."""


class TaxDecision(BaseModel):
    """What an answer means for the linked tax entry."""

    model_config = ConfigDict(extra="forbid")

    counts: bool = Field(default=True, description="False: the document does not belong in the tax return")
    purpose: Purpose | None = Field(default=None, description="What the expense was for")
    share_percent: int | None = Field(default=None, ge=0, le=100, description="Share that counts, in percent")


class QuestionOption(BaseModel):
    """One answer the user can pick."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80, description="The answer in the user's words")
    tax: TaxDecision | None = Field(default=None, description="Stored on the linked tax entry when picked")
    consequence: str | None = Field(
        default=None, max_length=200, description="One sentence: what happens when the user picks this"
    )
    recommended: bool = Field(default=False, description="Your recommendation; at most one answer, with a reason")


class QuestionBody(BaseModel):
    """A question for the user."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=200, description="Your own stable key for this question")
    question: str = Field(min_length=1, max_length=MAX_QUESTION)
    options: Annotated[list[QuestionOption], Field(min_length=2, max_length=4)]
    document_ids: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=10)
    tax_item_id: int | None = Field(default=None, ge=1)
    amount_cents: int | None = Field(default=None, ge=-(10**10), le=10**10)
    currency: str = Field(default="EUR", pattern=r"^[A-Z]{3}$")
    date: dt.date | None = None
    person: str | None = Field(default=None, max_length=100)
    reason: str | None = Field(default=None, max_length=200, description="Why you recommend the marked answer")


def _line(value: str | None) -> str | None:
    """Return *value* on one line without control characters."""
    text = " ".join("".join(c if c.isprintable() else " " for c in value or "").split())
    return text or None


def _by_key(db: Session, owner_id: str | None, key: str) -> AttentionItem | None:
    return (
        db.query(AttentionItem)
        .filter(
            AttentionItem.kind == KIND_AGENT_QUESTION,
            AttentionItem.agent_key == key,
            AttentionItem.owner_id == owner_id if owner_id is not None else AttentionItem.owner_id.is_(None),
        )
        .first()
    )


def editable_tax_item(db: Session, owner_id: str | None, item_id: Any) -> TaxItem | None:
    """Return the tax entry when *owner_id* may change it."""
    item = db.get(TaxItem, item_id) if item_id else None
    record = db.get(FileRecord, item.file_id) if item is not None else None
    if record is None or not has_file_role(record, owner_id, db, minimum_role=FILE_SHARE_ROLE_EDITOR):
        return None
    return item


def ask(
    db: Session, owner_id: str | None, agent_name: str | None, body: QuestionBody, readable: Callable[[int], bool]
) -> tuple[AttentionItem, bool]:
    """Store a question and return it with ``True``, or the existing one for the same key with ``False``.

    *readable* says whether the asker may see a document; one it may not see is reported as missing. Commits.
    """
    key = _line(body.key)
    question = _line(body.question)
    labels = [_line(option.label) for option in body.options]
    if not key or not question or not all(labels):
        raise AgentQuestionError("Key, question and answers must not be empty")
    existing = _by_key(db, owner_id, key)
    if existing is not None:
        return existing, False
    if len({str(label).casefold() for label in labels}) != len(labels):
        raise AgentQuestionError("The answers must differ")
    recommended = [f"a{number}" for number, option in enumerate(body.options, start=1) if option.recommended]
    reason = _line(body.reason)
    if len(recommended) > 1 or bool(recommended) != bool(reason):
        raise AgentQuestionError("Recommend at most one answer and say why in reason")

    files = list(dict.fromkeys(body.document_ids))
    if body.tax_item_id is not None:
        tax_item = editable_tax_item(db, owner_id, body.tax_item_id)
        if tax_item is None or not readable(int(tax_item.file_id)):
            raise AgentQuestionError("Tax entry not found")
        files = [int(tax_item.file_id), *(file_id for file_id in files if file_id != tax_item.file_id)]
    elif any(option.tax for option in body.options):
        raise AgentQuestionError("A tax decision needs tax_item_id")
    for file_id in files:
        if not readable(file_id):
            raise AgentQuestionError(f"Document {file_id} not found")

    waiting = db.query(AttentionItem.id).filter(
        AttentionItem.kind == KIND_AGENT_QUESTION,
        AttentionItem.state == STATE_OPEN,
        AttentionItem.owner_id == owner_id if owner_id is not None else AttentionItem.owner_id.is_(None),
    )
    if waiting.count() >= MAX_OPEN:
        raise AgentQuestionError(
            f"{MAX_OPEN} questions are waiting for the user already. Ask again after some answers."
        )

    options = [{"key": f"a{number}", "label": label} for number, label in enumerate(labels, start=1)]
    context = {
        "file_ids": files,
        "tax_item_id": body.tax_item_id,
        "tax": {f"a{n}": option.tax.model_dump() for n, option in enumerate(body.options, start=1) if option.tax},
        "amount_cents": body.amount_cents,
        "currency": body.currency,
        "date": body.date.isoformat() if body.date else None,
        "person": _line(body.person),
        "consequences": {
            f"a{n}": text for n, option in enumerate(body.options, start=1) if (text := _line(option.consequence))
        },
        "recommended": recommended[0] if recommended else None,
        "reason": reason,
    }
    item = AttentionItem(
        kind=KIND_AGENT_QUESTION,
        owner_id=owner_id,
        # The first document carries the question: when it is deleted for good, the question goes with it.
        file_id=files[0] if files else None,
        question=question,
        options=json.dumps(options),
        answerable_by=json.dumps(BY_OWNER),
        agent_may_answer=False,  # an assistant must not answer its own question
        context=json.dumps({name: value for name, value in context.items() if value}),
        state=STATE_OPEN,
        agent_name=(_line(agent_name) or "")[:100] or None,
        agent_key=key,
    )
    db.add(item)
    try:
        db.flush()
        attention_events.announce_created(db, item)
        db.commit()
    except IntegrityError:  # the same key at the same moment
        db.rollback()
        existing = _by_key(db, owner_id, key)
        if existing is None:
            raise
        return existing, False
    logger.info("Agent question %s stored", item.id)
    return item, True


def answer_view(item: AttentionItem) -> dict[str, Any]:
    """The question with its answer, as the asker reads it."""
    labels = {option["key"]: option["label"] for option in options_of(item)}
    context = context_of(item)
    return {
        "question_id": item.id,
        "key": item.agent_key,
        "question": item.question,
        "options": list(labels.values()),
        "state": item.state,
        "answer": labels.get(str(item.answer_key)),
        "answer_text": item.answer_text,
        "answered_at": item.answered_at.isoformat() if item.answered_at and item.state != STATE_OPEN else None,
        "document_ids": context.get("file_ids") or [],
        "tax_item_id": context.get("tax_item_id"),
    }


def list_answers(
    db: Session,
    owner_id: str | None,
    *,
    state: str | None = None,
    keys: list[str] | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return the user's agent questions with their answers, newest first."""
    if state is not None and state not in STATES:
        raise AgentQuestionError("Unknown state")
    query = db.query(AttentionItem).filter(
        AttentionItem.kind == KIND_AGENT_QUESTION,
        AttentionItem.owner_id == owner_id if owner_id is not None else AttentionItem.owner_id.is_(None),
    )
    if state:
        query = query.filter(AttentionItem.state == state)
    if keys:
        query = query.filter(AttentionItem.agent_key.in_(keys))
    total = query.count()
    rows = query.order_by(AttentionItem.id.desc()).offset(offset).limit(min(limit, MAX_PAGE)).all()
    end = offset + len(rows)
    return {
        "total": total,
        "next_offset": end if end < total else None,
        "questions": [answer_view(item) for item in rows],
    }


def store_tax_decision(
    db: Session, item: AttentionItem, answer_key: str, text: str | None, actor: str | None
) -> Callable[[], None] | None:
    """Write the picked answer to the linked tax entry; return what has to run after the commit.

    An answer with a decision confirms or rejects the entry. Free words alone only become its reason: what they
    mean for the return is for the asker to suggest and for the user to confirm.
    """
    from app.tasks.agent_sidecar import property_memberships, queue_property_index, queue_sidecar_refresh
    from app.utils.receipt_inbox import queue_after_confirm
    from app.utils.tax_learning import settle
    from app.utils.tax_review import after_answers

    context = context_of(item)
    decision = (context.get("tax") or {}).get(answer_key)
    entry = editable_tax_item(db, actor, context.get("tax_item_id"))
    if entry is None or (decision is None and not text):
        return None
    file_id = int(entry.file_id)
    before = property_memberships(db, file_id)
    if text:
        entry.reason = text[:300]
    confirmed = False
    if decision is not None:
        labels = {option["key"]: option["label"] for option in options_of(item)}
        if not text:
            entry.reason = labels[answer_key][:300]
        if decision.get("purpose"):
            entry.purpose = decision["purpose"]
        if decision.get("share_percent") is not None:
            entry.share_percent = decision["share_percent"]
        confirmed = bool(decision.get("counts")) and entry.status != "confirmed"
        entry.status = "confirmed" if decision.get("counts") else "rejected"
        entry.source = "user"
        settle(entry)

    def after_commit() -> None:
        queue_sidecar_refresh(file_id, db)
        record = db.get(FileRecord, file_id)
        if record is not None:
            queue_property_index(record.owner_id, before ^ property_memberships(db, file_id))
        if confirmed:
            queue_after_confirm(db, file_id)
        if decision is not None:
            after_answers(db, [entry])

    return after_commit


def open_questions_query(db: Session, owner_id: str | None) -> Query:
    """The open questions assistants asked *owner_id*, without those the person pushed back."""
    query = db.query(AttentionItem).filter(AttentionItem.kind == KIND_AGENT_QUESTION, AttentionItem.state == STATE_OPEN)
    now = dt.datetime.now(dt.timezone.utc)
    query = query.filter(or_(AttentionItem.snooze_until.is_(None), AttentionItem.snooze_until <= now))
    return query.filter(AttentionItem.owner_id == owner_id) if settings.multi_user_enabled else query


def open_questions(db: Session, owner_id: str | None) -> list[dict[str, Any]]:
    """Return the open questions for the web page, oldest first, with titles of documents the user may see."""
    items = open_questions_query(db, owner_id).order_by(AttentionItem.id).limit(MAX_OPEN).all()
    wanted = {file_id for item in items for file_id in context_of(item).get("file_ids") or []}
    titles = {
        int(record.id): record.document_title or record.original_filename or f"#{record.id}"
        for record in db.query(FileRecord).filter(FileRecord.id.in_(wanted))
        if has_file_role(record, owner_id, db)
    }
    result = []
    for item in items:
        context = context_of(item)
        entry = editable_tax_item(db, owner_id, context.get("tax_item_id"))
        decisions = context.get("tax") or {} if entry is not None else {}
        result.append(
            {
                "id": item.id,
                "agent": item.agent_name,
                "question": item.question,
                "options": [{**option, "tax": decisions.get(option["key"])} for option in options_of(item)],
                "documents": [{"id": i, "title": titles[i]} for i in context.get("file_ids") or [] if i in titles],
                "tax_item": entry,
                "amount_cents": context.get("amount_cents"),
                "currency": context.get("currency"),
                "date": dt.date.fromisoformat(context["date"]) if context.get("date") else None,
                "person": context.get("person"),
                "created_at": item.created_at,
            }
        )
    return result


def open_question_count(db: Session, owner_id: str | None) -> int:
    """Count the open questions of assistants."""
    return open_questions_query(db, owner_id).count()

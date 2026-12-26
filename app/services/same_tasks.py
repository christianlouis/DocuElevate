"""The same payment or date in several letters is one task.

An invoice that was scanned twice, a contract with its confirmation, or a monthly bill that repeats the end of the
contract each name the same thing. Nothing about that is stored: it follows from the facts, so a corrected amount or
date separates them again. The rule prefers two entries too many over a payment that nobody sees.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import ContractDocument, DocumentFact, FileRecord
from app.utils.contracts import provider_key, reference_key

PAYMENT = "payment_due"
_DAY = re.compile(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b")
_WORD = re.compile(r"[^\W\d_]{4,}")
_MIN_NUMBER = 5
_STEM = 6
_IDS_AT_ONCE = 5000


@dataclass(frozen=True)
class Task:
    """What decides whether a fact is the same task as another one."""

    id: int
    file_id: int
    owner_id: str | None
    kind: str
    due: dt.date | None
    cents: int | None
    currency: str | None
    label: str
    reference: str
    #: Who sent the letter and who gets the money, without legal forms.
    names: frozenset[str]
    contracts: frozenset[int]
    can_pay: bool
    resolved_at: dt.datetime | None


def correspondent_of(ai_metadata: Any) -> str | None:
    """Return who sent a letter, from its stored details."""
    try:
        meta = json.loads(ai_metadata or "{}")
    except (TypeError, ValueError):
        return None
    value = meta.get("correspondent") if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value.strip().lower() != "unknown" else None


def _numbers(reference: str) -> set[str]:
    """Return the numbers in a payment reference: "Contract account 30071425" and "30071425" share one."""
    parts = (reference_key(part) for part in _DAY.sub(" ", reference).split())
    return {part for part in parts if len(part) >= _MIN_NUMBER and any(char.isdigit() for char in part)}


def _same_reference(a: str, b: str) -> bool | None:
    """Say whether two references name the same number; None when one of them names none."""
    if not any(char.isdigit() for char in a) or not any(char.isdigit() for char in b):
        return None
    return reference_key(a) == reference_key(b) or bool(_numbers(a) & _numbers(b))


def _same_words(a: str, b: str) -> bool:
    """Say whether two descriptions mean the same: at least half of their words, by how these begin, are in both."""
    words_a, words_b = ({word[:_STEM] for word in _WORD.findall(text.casefold())} for text in (a, b))
    return bool(words_a) and 2 * len(words_a & words_b) >= len(words_a | words_b)


def is_same(a: Task, b: Task) -> bool:
    """Say whether two facts with the same kind, day and amount are one task."""
    if a.file_id == b.file_id or not a.names & b.names:
        return False  # one letter names two things on purpose, such as two instalments
    if a.contracts and b.contracts and not a.contracts & b.contracts:
        return False
    reference = _same_reference(a.reference, b.reference)
    if reference is False:
        return False
    if a.kind == PAYMENT and a.cents:
        return a.due is not None or reference is True  # the same amount without a day may be next month's bill
    return _same_words(a.label, b.label)


def load(db: Session, query: Query) -> list[Task]:
    """Read what :func:`group` needs from a *query* over ``DocumentFact`` joined to ``FileRecord``."""
    rows = query.with_entities(
        DocumentFact.id,
        DocumentFact.file_id,
        DocumentFact.owner_id,
        DocumentFact.kind,
        DocumentFact.due_date,
        DocumentFact.amount_cents,
        DocumentFact.currency,
        DocumentFact.label,
        DocumentFact.payment_reference,
        DocumentFact.payee,
        DocumentFact.iban.isnot(None).label("can_pay"),
        DocumentFact.resolved_at,
        FileRecord.ai_metadata,
    ).all()
    contracts: dict[int, set[int]] = defaultdict(set)
    files = sorted({int(row.file_id) for row in rows})
    for start in range(0, len(files), _IDS_AT_ONCE):
        for file_id, contract_id in db.query(ContractDocument.file_id, ContractDocument.contract_id).filter(
            ContractDocument.file_id.in_(files[start : start + _IDS_AT_ONCE])
        ):
            contracts[int(file_id)].add(int(contract_id))
    return [
        Task(
            id=int(row.id),
            file_id=int(row.file_id),
            owner_id=row.owner_id,
            kind=str(row.kind),
            due=row.due_date,
            cents=row.amount_cents,
            currency=row.currency,
            label=str(row.label or ""),
            reference=str(row.payment_reference or ""),
            names=frozenset(filter(None, map(provider_key, (correspondent_of(row.ai_metadata), row.payee)))),
            contracts=frozenset(contracts[int(row.file_id)]),
            can_pay=bool(row.can_pay),
            resolved_at=row.resolved_at,
        )
        for row in rows
    ]


def group(tasks: Iterable[Task]) -> list[list[Task]]:
    """Put the facts of one task together. The first of each group stands for it: payable if possible, then newest.

    Closed facts belong together only when they were closed together, so that opening one opens those and no others.
    """
    found: list[list[Task]] = []
    similar: dict[tuple[Any, ...], list[list[Task]]] = defaultdict(list)
    for task in sorted(tasks, key=lambda one: (not one.can_pay, -one.file_id, -one.id)):
        key = (task.owner_id, task.kind, task.due, task.cents, task.currency, task.resolved_at)
        place = next((some for some in similar[key] if all(is_same(task, one) for one in some)), None)
        if place is None:
            place = []
            similar[key].append(place)
            found.append(place)
        place.append(task)
    return found


def repeated(db: Session, query: Query) -> frozenset[int]:
    """Return the ids of the facts in *query* that another one in it stands for."""
    return frozenset(one.id for some in group(load(db, query)) for one in some[1:])


def twins(db: Session, fact: DocumentFact) -> list[DocumentFact]:
    """Return the other facts of the same task and status. Ask before the status of *fact* changes."""
    query = (
        db.query(DocumentFact)
        .join(FileRecord, FileRecord.id == DocumentFact.file_id)
        .filter(
            DocumentFact.owner_id.is_(None) if fact.owner_id is None else DocumentFact.owner_id == fact.owner_id,
            DocumentFact.kind == fact.kind,
            DocumentFact.status == fact.status,
            DocumentFact.due_date.is_(None) if fact.due_date is None else DocumentFact.due_date == fact.due_date,
            FileRecord.deleted_at.is_(None),
        )
    )
    for some in group(load(db, query)):
        ids = {one.id for one in some}
        if fact.id in ids:
            return db.query(DocumentFact).filter(DocumentFact.id.in_(ids - {int(fact.id)})).all()
    return []


def may_change_twins(fact: DocumentFact, actor: str | None) -> bool:
    """Only the owner's word counts for the owner's other letters, not that of somebody who may edit one of them."""
    return not settings.multi_user_enabled or (actor is not None and fact.owner_id == actor)


def follow(db: Session, fact: DocumentFact, others: Iterable[DocumentFact], actor: str | None, channel: str) -> None:
    """Give the *others* of a task the status that *fact* has now, and close their questions. The caller commits."""
    from app.utils.attention_items import KIND_FACT_DUE, close_for_file

    for other in others:
        other.status = fact.status  # first: a change of the status clears the payment
        other.resolved_at = fact.resolved_at
        other.paid_on, other.paid_line_id = fact.paid_on, fact.paid_line_id
        if fact.status != "open":
            close_for_file(
                db,
                KIND_FACT_DUE,
                int(cast(int, other.file_id)),
                actor=actor,
                channel=channel,
                match={"fact_id": other.id},
            )

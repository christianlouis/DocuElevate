"""Matters in the new interface (#1937): the list, and one page per matter with its letters, state and next step.

What a person may see comes from :func:`app.services.matters.visible_matters`, and every change goes through the API of
``app/api/matters.py``. The scripts are ``matter.js`` and, for choosing a letter, ``letter-picker.js``.
"""

import datetime as dt
import json
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy import case, func
from sqlalchemy.orm import Session, defer

from app.models import DocumentFact, FileRecord, Matter, MatterDocument
from app.services import letter_proofs
from app.services import matters as service
from app.services.letters import FAILED, sent_as
from app.services.payment_reminders import claims_of, describe, describe_extra, replaced_payments
from app.utils.attention_items import document_name
from app.utils.i18n import detect_language
from app.utils.money import shown_money
from app.utils.protection import metadata_of
from app.utils.user_scope import apply_owner_filter
from app.views.base import render_next_page

MATTERS_PATH = "/matters"
PAGE_SIZE = 50
#: How many other matters the page offers to move a letter to or to merge with.
MAX_OTHERS = 50


def _letters(db: Session, request: Request, matter_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    """Return the letters of each matter that the person may see, the oldest first."""
    rows = apply_owner_filter(
        db.query(MatterDocument, FileRecord)
        .join(FileRecord, FileRecord.id == MatterDocument.file_id)
        .options(defer(FileRecord.ocr_text))
        .filter(MatterDocument.matter_id.in_(list(matter_ids)), MatterDocument.status == service.LINKED),
        request,
    )
    found: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for link, record in rows:
        found[int(link.matter_id)].append(
            {
                "id": int(record.id),
                "title": document_name(record),
                "day": service.letter_day(record),
                "out": link.direction == "out",
                "with": service.counterparty_of(metadata_of(record), str(link.direction)),
                "numbers": _numbers(link.reason),
            }
        )
    for letters in found.values():
        letters.sort(key=lambda letter: (letter["day"] or dt.date.min, letter["id"]))
    return found


def _numbers(reason: str | None) -> list[str]:
    """Return the shared numbers that linked a letter, as printed."""
    try:
        numbers = json.loads(reason or "{}").get("numbers") or []
    except (AttributeError, ValueError):
        return []
    return [str(number) for number in numbers] if isinstance(numbers, list) else []


def _facts(
    db: Session,
    file_ids: Iterable[int],
    language: str,
    today: dt.date,
    own: bool,
    replaced: frozenset[int] | None = None,
) -> dict[int, list[dict]]:
    """Return what each letter asks for, the soonest first. When a payment left the bank account only the owner sees.

    *replaced* are payments that another letter asks for again; they are no next step.
    """
    rows = (
        db.query(DocumentFact)
        .filter(DocumentFact.file_id.in_(list(file_ids)), DocumentFact.status.in_(("open", "done")))
        .order_by(DocumentFact.due_date.is_(None), DocumentFact.due_date, DocumentFact.id)
    )
    replaced = replaced or frozenset()
    found: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for fact in rows:
        is_open = fact.status == "open"
        money = fact.amount_cents is not None
        found[int(fact.file_id)].append(
            {
                "label": fact.label,
                "amount": shown_money(int(fact.amount_cents), str(fact.currency or "EUR"), language) if money else "",
                "due": fact.due_date,
                "open": is_open,
                "replaced": fact.id in replaced,
                "late": bool(is_open and fact.id not in replaced and fact.due_date and fact.due_date < today),
                "paid": fact.paid_on if own else None,
            }
        )
    return found


def _next_step(letters: list[dict[str, Any]], facts: dict[int, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """Return the earliest thing that is still open, one without a date only when nothing has a date."""
    steps = [{**fact, "letter": letter["id"]} for letter in letters for fact in facts.get(letter["id"], ())]
    steps = [step for step in steps if step["open"] and not step["replaced"]]
    return min(steps, key=lambda step: step["due"] or dt.date.max, default=None)


def find(db: Session, request: Request, matter_id: int) -> Matter | None:
    """Return a matter the person may see."""
    return service.visible_matters(db, request).filter(Matter.id == matter_id).first()


def _list_context(request: Request, db: Session, done: bool, offset: int) -> dict[str, Any]:
    language, today = detect_language(request), dt.date.today()
    query = service.visible_matters(db, request).order_by(Matter.state_at.desc(), Matter.id.desc())
    more = False
    if done:
        rows = query.filter(Matter.state == service.DONE).offset(offset).limit(PAGE_SIZE + 1).all()
        rows, more = rows[:PAGE_SIZE], len(rows) > PAGE_SIZE
    else:
        rows = query.filter(Matter.state != service.DONE).all()
    ids = [int(row.id) for row in rows]
    letters = _letters(db, request, ids)
    replaced = frozenset() if done else replaced_payments(db, matter_ids=ids)
    facts = _facts(db, [one["id"] for group in letters.values() for one in group], language, today, False, replaced)
    shown = []
    for matter in rows:
        own_letters = letters.get(int(matter.id), [])
        if not own_letters:  # all of them are in the trash
            continue
        shown.append(
            {
                "id": matter.id,
                "title": matter.title,
                "state": matter.state,
                "until": matter.waiting_until,
                "count": len(own_letters),
                "last": own_letters[-1]["day"],
                "step": None if done else _next_step(own_letters, facts),
            }
        )
    if not done:
        # What has a date comes first, the soonest on top; the rest stays in the order of the last change.
        shown.sort(key=lambda one: (one["step"] or {}).get("due") or one["until"] or dt.date.max)
    return {
        "done": done,
        "groups": [
            (state, [one for one in shown if one["state"] == state])
            for state in ((service.DONE,) if done else (service.OPEN, service.WAITING))
            if any(one["state"] == state for one in shown)
        ],
        "next_offset": offset + PAGE_SIZE if more else None,
    }


def matters_page(request: Request, db: Session, done: bool, offset: int) -> Response | None:
    """Return the list of matters, or ``None`` for the classic interface."""
    return render_next_page(request, "matters.html", lambda: _list_context(request, db, done, offset), db)


def _others(db: Session, request: Request, matter: Matter) -> list[dict[str, Any]]:
    """Return the other matters of the same person, those with the same sender first, then the last changed."""
    same_owner = Matter.owner_id.is_(None) if matter.owner_id is None else Matter.owner_id == matter.owner_id
    same_sender = func.coalesce(Matter.counterparty_key, "") == (matter.counterparty_key or "")
    rows = (
        service.visible_matters(db, request)
        .filter(Matter.id != matter.id, same_owner)
        .order_by(case((same_sender, 0), else_=1), Matter.updated_at.desc(), Matter.id.desc())
        .limit(MAX_OTHERS)
        .all()
    )
    letters = _letters(db, request, [int(row.id) for row in rows])
    return [
        {"id": int(row.id), "title": row.title, "letters": [one["id"] for one in letters[int(row.id)]]}
        for row in rows
        if letters.get(int(row.id))
    ]


def _claim(db: Session, matter: Matter, language: str) -> dict[str, Any] | None:
    """Return what the newest payment reminder of a matter is about: its invoices, their payment and what was added."""
    claims = claims_of(db, int(matter.id), str(matter.owner_id) if matter.owner_id else None)
    if not claims:
        return None
    claim = claims[-1]
    return {
        "reminder": claim.letter,
        "extra": describe_extra(claim, language),
        "invoices": [
            {
                "id": one.letter.id,
                "title": one.letter.title,
                "amount": shown_money(one.letter.cents, one.letter.currency, language) if one.letter.cents else "",
                "state": one.state,
                "text": describe(one, claim.statement_day, language),
            }
            for one in claim.invoices
        ],
    }


def _context(request: Request, db: Session, matter: Matter) -> dict[str, Any]:
    language, today = detect_language(request), dt.date.today()
    own = service.is_own(request, matter.owner_id)
    letters = _letters(db, request, [int(matter.id)]).get(int(matter.id), [])
    replaced = replaced_payments(db, matter_ids=[int(matter.id)])
    facts = _facts(db, [one["id"] for one in letters], language, today, own, replaced)
    ids, owner = [one["id"] for one in letters], str(matter.owner_id or "default")
    sent = sent_as(db, owner, ids) if own else {}
    posted = letter_proofs.proofs_of(db, owner, ids) if own else {}
    last = letters[-1]["id"] if letters else 0
    days = [one["sent_at"].date() for one in sent.get(last, []) if one["stage"] != FAILED and one["sent_at"]]
    days += [one["sent_on"] for one in posted.get(last, [])]
    numbers = [number for letter in letters for number in letter["numbers"]]
    return {
        "matter": matter,
        "own": own,
        "answer": next((one["id"] for one in reversed(letters) if not one["out"]), None) if own else None,
        "letters": [
            {
                **one,
                "facts": facts.get(one["id"], []),
                "sent": sent.get(one["id"], []),
                "posted": posted.get(one["id"], []),
            }
            for one in letters
        ],
        "numbers": list(dict.fromkeys(numbers)),
        "step": _next_step(letters, facts),
        "claim": _claim(db, matter, language) if own else None,
        "others": _others(db, request, matter) if own else [],
        "today": today,
        # Own letters first, the newest on top: they are what somebody posts.
        "postable": sorted(reversed(letters), key=lambda one: not one["out"]),
        # Nothing came after the last letter that went out.
        "ask_again": bool(days) and matter.state == service.OPEN and matter.waiting_until is None,
        "wait_until": service.ask_again_on(days, today),
    }


def matter_page(request: Request, db: Session, matter: Matter) -> Response | None:
    """Return the page of a matter the person may see, or ``None`` for the classic interface."""
    return render_next_page(request, "matter.html", lambda: _context(request, db, matter), db)


def matter_of_letter(db: Session, request: Request, record: FileRecord) -> dict[str, Any]:
    """Return what the page of a letter says about its matter: ``current``, a ``hint``, and whether it may be placed."""
    own = service.is_own(request, record.owner_id) and service.takes_part(db, record)
    linked = service.linked_matter(db, int(record.id))
    current = find(db, request, int(linked.id)) if linked else None
    near = service.hint_for(db, record) if own and linked is None else None
    return {
        "current": current,
        "hint": find(db, request, int(near.id)) if near else None,
        "can_place": own and linked is None,
    }
